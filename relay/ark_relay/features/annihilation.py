"""Shared parts of the two OK-WW weekly switches (garden.py, weeklyboss.py).

Both switches add or remove one entry in `Additional Tasks to Run After Daily
Task` of OK-WW's master `DailyTask.json`, book the game week in which the task is
done, and clear that booking once the week rolls over. The week boundary is
`annihilation.week_key`.
"""
from __future__ import annotations

import logging
import urllib.error
import json
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.core.statestore import StateStore
from ark_relay.core.config import SERVER_TZ, master_config_dir, atomic_write_text, backup_file
from ark_relay.core import texts, mastercfg

KEY = "Additional Tasks to Run After Daily Task"
DAILY = "DailyTask.json"


def master_file(automas_dir, name: str) -> "Path | None":
    """`name` in OK-WW's master config folder (the folder that holds DailyTask.json),
    or None when that folder cannot be found."""
    d = master_config_dir(automas_dir, DAILY)
    return (d / name) if d else None


class WeekGate:
    """Bookkeeping shared by GardenGate and WeeklyBossGate.

    State lives in state.json under `weekly.<STATE_KEY>` as {"done_week": <week_key>, ...}.
    Subclasses set NAME (shown to the user), STATE_KEY, REOPENED (the log line
    written when the booking is cleared, with %s for last week) and `_log` (their
    module's logger), and provide week_line().
    """

    NAME = ""
    STATE_KEY = ""
    REOPENED = ""
    _log = logging.getLogger("ark.weekgate")

    def __init__(self, state_dir: Path, automas_dir=None):
        self._store = StateStore(state_dir)
        self.state_dir = state_dir
        self.automas_dir = automas_dir

    def _load(self) -> dict:
        return dict(self._store.get("weekly", self.STATE_KEY) or {})

    def _save(self, data: dict) -> None:
        self._store.set("weekly", self.STATE_KEY, dict(data))

    def week_line(self, now: "datetime | None" = None) -> str:
        raise NotImplementedError

    def maybe_reopen(self, now: "datetime | None" = None) -> str:
        """Called at boot. Once the week has rolled over, clears last week's
        booking and returns week_line(); returns "" when it has not."""
        state = self._load()
        done = state.get("done_week")
        week = week_key(now or datetime.now(tz=SERVER_TZ))
        if not done or done == week:
            return ""
        state.pop("done_week", None)
        self._save(state)
        self._log.info(self.REOPENED, done)
        return self.week_line(now)


log = logging.getLogger("ark.annihilation")
_FILE_ERR_SAID: set[str] = set()

# Info.Annihilation's "off" value (AUTO-MAS MAA user config; any other value is
# the stage to fight, e.g. "Annihilation").
SWITCH_OFF = "Close"


def _script_config(automas_dir: Path) -> Path:
    return Path(automas_dir) / "config" / mastercfg.SCRIPTS


def _maa_users(data: dict):
    """Every MAA user-config node, found by the script's type rather than by name."""
    for entry, node in mastercfg.iter_nodes(data):
        if entry.get("type") != "MaaConfig":
            continue
        for user in mastercfg.script_users(entry, node).values():
            if isinstance(user, dict):
                yield user


def week_key(now: datetime) -> str:
    """Which game-week a moment belongs to. Weekly reset is Monday 04:00.

    Anything before 04:00 on Monday still belongs to the week that is ending,
    so a run at 03:00 must not be credited to the new week and skip it. The
    same marker AUTO-MAS writes to Data.AnnihilationCompletedWeek
    (f"{iso_year:04d}-W{iso_week:02d}" on the UTC+4 game day, AutoProxy
    _current_week_marker): Beijing time minus 4 hours is that day.
    """
    srv = now.astimezone(SERVER_TZ)
    shifted = srv - timedelta(hours=4)
    monday = shifted - timedelta(days=shifted.weekday())
    return monday.strftime("%G-W%V")


# _maa_user's failure currently said (at most one), so a lasting one is said once,
# not per call. Mutated in place, like statestore's _CORRUPT_SAID.
_READ_SAID: set[str] = set()


def _maa_user(automas_dir: Path | None) -> dict:
    """The MAA account's config, {} when unreadable. **Ask the backend first** -
    the file may not have been refreshed yet.

    While AUTO-MAS is running, what is in the file is neither what it holds in
    memory nor what will eventually be persisted, so the file is read only when
    nothing answers on the backend's port (_backend_unreachable).

    Once the machine is going down the backend is not asked either: the last state
    push (service.py:SvcStop with phone.STOP_WHY, app_main.py stop-push) runs while
    Windows tears AUTO-MAS down, so the call fails for no reason but the stop -
    10-11 21:46:43, ConnectionResetError 10054 one second after service.STOP_NOTICE,
    pushed to the group as a relay error under this logger. That push reads everything
    else of AUTO-MAS from the files too (phone.state_payload, snapshot.read skips the
    AUTO-MAS sections), and this is a read only, so no in-memory copy can be written
    over. This includes the relay's own 60-second power-off countdown
    (errwatch.relay_shutdown_issued), as snapshot.read's down() does; a plain service
    stop is not the machine going down (_going_down).
    """
    if not _going_down():
        try:
            from ark_relay.features.commands import _find_user  # noqa: PLC0415 - avoids an import cycle
            user = _find_user("MAA")[2]
        except Exception as exc:  # noqa: BLE001 - only "backend down" may fall back to the file
            if not _backend_unreachable(exc):
                # Something is listening (HTTP error, timeout, no "MAA", odd answer), so
                # the file is the stale copy the docstring warns about.
                # Said once per condition: the phone's state publish calls this constantly.
                if "backend-error" not in _READ_SAID:
                    log.debug("AUTO-MAS 后端有回应但读不出方舟账号设置（%s: %s）", type(exc).__name__, exc)
                    log.warning("AUTO-MAS 后端有回应但读不出方舟账号的设置，不拿配置文件里的旧值顶替", exc_info=True)
                    _READ_SAID.add("backend-error")
                return {}
        else:
            _READ_SAID.clear()
            return user if isinstance(user, dict) else {}
    _READ_SAID.clear()
    if not automas_dir:
        return {}
    cfg_path = _script_config(automas_dir)
    try:
        data = mastercfg.read(cfg_path)
    except FileNotFoundError:
        _FILE_ERR_SAID.discard("file-error")
        return {}
    except (OSError, ValueError) as exc:
        if "file-error" not in _FILE_ERR_SAID:
            from ark_relay.features import errwatch  # noqa: PLC0415
            _FILE_ERR_SAID.add("file-error")
            log.debug("调度程序方舟设置 %s 读不出来（%s: %s）", cfg_path, type(exc).__name__, exc)
            log.warning("调度程序里的方舟设置读不出来，剿灭开关检查这一轮先跳过", exc_info=True,
                        extra=errwatch.no_hold())
        return {}
    _FILE_ERR_SAID.discard("file-error")
    for user in _maa_users(data):
        return user
    return {}


def _going_down() -> bool:
    """The machine itself is on its way down (snapshot.read's down() too): the relay's own
    power-off (errwatch.relay_shutdown_issued), or Windows shutting down - SvcShutdown ran
    (errwatch.os_shutdown) or the session reports SM_SHUTTINGDOWN. Not a plain service stop
    (`sc stop`, the self-update restart): the machine and AUTO-MAS stay up then, so a read
    that fails is a fault and is said (until 2026-10-12 errwatch.going_down(), which counts
    any service stop, kept it from the group)."""
    from ark_relay.features import errwatch  # noqa: PLC0415 - imported where used, as snapshot.read does
    return errwatch.relay_shutdown_issued() or errwatch.os_shutdown() or errwatch.system_shutting_down()


def _field(user: dict, section: str, key: str) -> str:
    return str((user.get(section) or {}).get(key) or "")


def _backend_unreachable(exc: BaseException) -> bool:
    """Whether nothing answered: the connection to the backend was refused.

    That is the one state in which editing scripts.yaml is safe - no
    AUTO-MAS process holds an in-memory copy to write back over it. An HTTP
    error, a timeout on an accepted connection, a missing "MAA" script or a
    malformed answer all mean something is listening, and a file edit then is
    silently undone while the caller reports success.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    return isinstance(exc, ConnectionRefusedError)


class WeeklyGate:
    """This game-week's annihilation status, read from AUTO-MAS.

    The same NAME / settings / week_line as the weekly garden and the weekly boss,
    for the shared new-week notice and the phone; the bookkeeping and the switch
    are AUTO-MAS's (module docstring).
    """

    NAME = "明日方舟 · 剿灭"

    def __init__(self, state_dir: Path, automas_dir: Path | None):
        # state_dir is unused now; kept so every weekly gate is built the same way.
        self.automas_dir = automas_dir

    def _status(self, now: datetime | None) -> "tuple[bool | None, str]":
        """(done this week, the switch); done is None when AUTO-MAS could not be read."""
        week = week_key(now or datetime.now(tz=SERVER_TZ))
        user = _maa_user(self.automas_dir) if self.automas_dir else {}
        if not user:
            return None, ""
        return (_field(user, "Data", "AnnihilationCompletedWeek") == week,
                str(mastercfg.get(user, "Annihilation") or ""))

    def settings(self, now: datetime | None = None) -> dict:
        """{"本周已完成": True / False, or None when AUTO-MAS could not be read, "当前": the switch}.

        None is not "not done": callers say 读不到 for it (week_line, plan.py)."""
        done, current = self._status(now)
        return {"本周已完成": done, "当前": current}

    def week_line(self, now: datetime | None = None) -> str:
        done, current = self._status(now)
        if done is None:
            return f"{self.NAME}：读不到调度程序记的本周进度"
        if done:
            return f"{self.NAME}：本周已打满，暂停到下周一"
        if current == SWITCH_OFF:
            return f"{self.NAME}：本周还没打满，开关关着，这周不会打"
        return f"{self.NAME}：本周还没打满，开关开着（{current or '读不到'}）"

    def switch_off_line(self, now: datetime | None = None) -> str:
        """The alarm text when the switch is "Close" with no completed week on record; "" otherwise.

        AUTO-MAS never turns Info.Annihilation back on and the relay no longer
        writes it (module docstring), so a switch left off means no annihilation
        this week or any later one. Unreadable (done None) is not this alarm.
        """
        done, current = self._status(now)
        if done is False and current == SWITCH_OFF:
            return texts.annihilation_off_body(self.NAME)
        return ""


_log_garden = logging.getLogger("ark.garden")

TASK_NAME = "Check Weekly Garden"
MARKER = "DailyTask.json"


class GardenGate(WeekGate):
    """Which game week the weekly garden was done in."""

    NAME = "鸣潮 · 周常乐园"
    STATE_KEY = "garden"
    REOPENED = "新的一周，周常乐园记账已清（上周 %s）"
    _log = _log_garden

    def __init__(self, state_dir: Path, automas_dir=None):
        super().__init__(state_dir, automas_dir)
        self._last_write_error = ""     # the last failure logged by enforce(), so it is logged once

    # ---------- for the phone page and the notifications ----------

    def settings(self, now: datetime | None = None) -> dict:
        s = self._load()
        week = week_key(now or datetime.now(tz=SERVER_TZ))
        return {"本周已完成": s.get("done_week") == week}

    def week_line(self, now: datetime | None = None) -> str:
        v = self.settings(now)
        if v["本周已完成"]:
            return f"{self.NAME}：本周已完成，暂停检查到下周一"
        return f"{self.NAME}：本周还没做，每趟都会去检查"

    # ---------- done for this week ----------

    def on_success(self, now: datetime | None = None) -> str:
        """Called when the report shows the weekly garden as done for the week.

        Only books it; does not write the config. Writing is left to `enforce()`:
        at this moment the queue is most likely still running the next script, and
        the config is locked while a task runs, so writing now would certainly fail.
        """
        now = now or datetime.now(tz=SERVER_TZ)
        week = week_key(now)
        state = self._load()
        if state.get("done_week") == week:
            return ""
        state["done_week"] = week
        self._save(state)
        _log_garden.info("本周周常乐园已完成，待脚本停下后关闭检查（周一 04:00 后恢复）")
        return f"{self.NAME}：本周已完成，暂停检查到下周一"

    # ---------- push the switch to where it should be ----------

    def enforce(self, now: datetime | None = None) -> bool:
        """Push the switch to where it should be. Returns whether anything changed.

        Must be safe to run repeatedly: turning it off once does not mean it stays
        off, and it has to come back on when Monday arrives.
        """
        now = now or datetime.now(tz=SERVER_TZ)
        week = week_key(now)
        state = self._load()
        want_on = state.get("done_week") != week      # like annihilation: no master switch, stop once done

        f = master_file(self.automas_dir, MARKER)
        if f is None:
            if self._last_write_error != "no-master":
                _log_garden.warning("找不到 OK-WW 母本 %s，周常乐园开关没法改", MARKER)
                self._last_write_error = "no-master"
            return False
        try:
            cfg = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if str(exc) != self._last_write_error:
                _log_garden.warning("读不了 %s：%s", f.name, exc)
                self._last_write_error = str(exc)
            return False
        tasks = list(cfg.get(KEY) or [])
        has = TASK_NAME in tasks
        if want_on == has:
            return False
        if want_on:
            tasks.append(TASK_NAME)
        else:
            tasks.remove(TASK_NAME)

        cfg[KEY] = tasks
        from ark_relay.core import engine  # noqa: PLC0415 - engine imports the features
        if engine.script_config_open(self.automas_dir, now):
            # AUTO-MAS copies its open 「设置脚本」 session back over the master when it
            # closes: a write now would be undone. The next enforce() tries again.
            if self._last_write_error != "script-config-open":
                _log_garden.info("调度程序正开着「设置脚本」，周常乐园开关等它关了再改")
                self._last_write_error = "script-config-open"
            return False
        # Atomic replace: AUTO-MAS may be copying this folder now; a torn JSON file stops OK-WW.
        try:
            backup_file(f, "garden", self.state_dir)
            atomic_write_text(f, json.dumps(cfg, ensure_ascii=False, indent=2))
        except OSError as exc:
            if str(exc) != self._last_write_error:
                _log_garden.warning("周常乐园开关写不进去：%s", exc)
                self._last_write_error = str(exc)
            return False
        try:
            back = TASK_NAME in (json.loads(f.read_text(encoding="utf-8")).get(KEY) or [])
        except (OSError, ValueError, AttributeError) as exc:
            back, why = None, f"读回来出错（{type(exc).__name__}: {exc}）"
        else:
            why = "读回来还是" + ("关着" if want_on else "开着")
        if back is not want_on:
            if why != self._last_write_error:
                _log_garden.warning("周常乐园开关写了但没对上：要%s，%s", "开" if want_on else "关", why)
                self._last_write_error = why
            return False
        self._last_write_error = ""
        if want_on:
            _log_garden.info("周常乐园检查已恢复")
        else:
            _log_garden.info("已关闭周常乐园检查（周一 04:00 后自动恢复）")
        return True
