"""Pre-shift updates, game client updates, Endfield windowed launch, and AUTO-MAS contract."""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast
import contextlib
import copy
import dataclasses
import hashlib
import importlib
import importlib.util
import inspect
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, dump_yaml, fx_dir, mas_queue, mas_script, run_parts, stagegate_fx, tmpdir, write_mas_yaml
from _fakes import FakeHb, Grab, Grab2, Notes5, Rows, _LogGrab, _Notifier, _Resp, _stub_win32

HERE = Path(__file__).resolve().parent
RELAY_ROOT = HERE.parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(RELAY_ROOT))

WIN32 = ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
         "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")
WIN32_COM = (*WIN32, "win32com", "win32com.client")
_MISSING = object()
_ALL_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# ------------------------------------------------------------ shared helpers

@contextmanager
def patched(obj, **attrs):
    saved = {k: getattr(obj, k, _MISSING) for k in attrs}
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield obj
    finally:
        for k, v in saved.items():
            if v is _MISSING:
                delattr(obj, k)
            else:
                setattr(obj, k, v)


def _raised(fn, *a, **k) -> str:
    try:
        fn(*a, **k)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return ""


def _write_files(root: Path, files: dict[str, str | bytes]) -> Path:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")
    return root


def _v510_stubs(P, **over):
    return patched(P, **{
        "_live_version": lambda: "v5.10.0",
        "_wait_for_version": lambda w, dl, *a, **k: "v5.10.0",
        "_mas_openapi_paths": lambda: set(P._MAS_CORE_PATHS) | set(P._MAS_V510_UPDATE_PATHS),
        "_mas_update_settings": lambda r: {"proxy": ""},
        "_mas_query_mirrorchyan": lambda v, s, purpose="check": {"version_name": "v5.10.1"},
        "_mas_precheck_v510": lambda l, s, st: ("ok", ""),
        "_mas_cleanup_old_stages": lambda r, k: None,
        "_mas_download_urls_v510": lambda v, l, s: ["https://example.invalid/a.zip"],
        "_mas_download_file": lambda u, d, **kw: "ok",
        "_mas_extract_setup_v510": lambda z: Path("AUTO-MAS-Setup.exe"),
        "_mas_close_backend": lambda st: None,
        "_mas_spawn_installer_v510": lambda ins, r: True,
        **over,
    })


class _WarnLog:
    def __init__(self):
        self.warned: list[str] = []
        self.infos: list[str] = []

    def info(self, msg, *a, **k):
        self.infos.append(msg % a if a else msg)

    def warning(self, msg, *a, **k):
        self.warned.append(msg % a if a else msg)

    def exception(self, msg, *a, **k):
        self.warned.append("EXC " + (msg % a if a else msg))


def _capture(logger, handler, level=logging.DEBUG):
    logger.addHandler(handler)
    logger.setLevel(level)
    return handler


def _launcher_tree(setup):
    root = tmpdir()
    lroot = root / "endfield" / "Hypergryph Launcher"
    gdir = lroot / "games" / "Endfield Game"
    _write_files(lroot, {"games/Endfield Game/Endfield.exe": "", "Launcher.exe": "", "1.6.0/Games.exe": ""})
    setup._is_file = lambda p: Path(str(p).replace("\\", "/")).is_file()
    setup._subdirs = lambda p: ([str(x) for x in Path(str(p).replace("\\", "/")).iterdir() if x.is_dir()]
                                if Path(str(p).replace("\\", "/")).is_dir() else [])
    return root, lroot, gdir, str(gdir / "Endfield.exe")


def _edit_json(path: Path, fn) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _maaend_copy(src: Path, edit=None) -> Path:
    d = tmpdir() / "maaend"
    shutil.copytree(src, d)
    _write_files(d, {"agent/go-service.exe": b""})
    if edit:
        edit(d)
    return d


def _endfield_cfg(st: Path | None = None):
    st = st or tmpdir()
    game = st / "hg" / "games" / "Endfield Game" / "Endfield.exe"
    _write_files(st, {
        "hg/games/Endfield Game/Endfield.exe": b"",
        "hg/Launcher.exe": b"",
        "maaend/config/mxu-MaaEnd.json": json.dumps({"savedDevice": {"connectedProgramPath": str(game)}}),
    })
    cfg = types.SimpleNamespace(state_dir=st, automas_dir=None, maa_dir=None, maaend_dir=st / "maaend", okww_dir=None)
    return st, cfg, game


def _ledger(st: Path, day: int, *rows: dict) -> None:
    (st / f"ledger-2026-09-{day:02d}.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )


def _row(script: str, ok: bool, raw: dict | None = None, *, day: int = 30, hms: str = "09:00:00",
         failed: list[str] | None = None) -> dict:
    tag = {"MAA": "maa", "OK-WW": "wuwa", "MaaEnd": "endfield"}.get(script, "x")
    out = {
        "script": script,
        "run_id": f"2026-09-{day:02d}/{tag}/{script}-{hms.replace(':', '-')}",
        "started": f"2026-09-{day:02d}T{hms}+08:00",
        "finished": f"2026-09-{day:02d}T{hms[:5]}:59+08:00",
        "ok": ok,
        "raw": raw or {},
    }
    if failed is not None:
        out["failed_tasks"] = failed
    return out


def _skip_rec(script: str = "MAA", queue: str = "早班", **extra) -> dict:
    return {"queue": queue, "queueId": "Q", "script": script, "scriptId": "S",
            "position": 0, "queueItemId": "I", "days": ["Friday"], **extra}


def _make_fake_desk(Line, Screen):
    class FakeDesk:
        def __init__(self, screens, *, uia_ok=None, ocr_fail=(), forbid=False):
            self.screens, self.uia_ok, self.ocr_fail, self.forbid = list(screens), uia_ok, set(ocr_fail), forbid
            self.clicks, self.uia_clicks, self.ocr_clicks = [], [], []

        def _guard(self):
            if self.forbid:
                raise AssertionError("forbidden desk call")

        def read(self, focus=None, settle_ms=0):
            self._guard()
            raw = self.screens.pop(0) if len(self.screens) > 1 else (self.screens[0] if self.screens else [])
            if isinstance(raw, Screen):
                return raw
            return Screen([Line(t, 100, 100 + 30 * i, 80, 20) for i, t in enumerate(raw)], Path("x.png"))

        def click_uia(self, text, focus=None):
            self._guard()
            if self.uia_ok is None:
                return False
            self.uia_clicks.append((focus, text))
            return bool(self.uia_ok)

        def click_text(self, text, focus=None, **_k):
            self._guard()
            self.clicks.append(text)
            self.ocr_clicks.append((focus, text))
            return text not in self.ocr_fail

        def click(self, x, y, focus=None):
            self._guard()
            self.clicks.append((x, y))
            self.ocr_clicks.append((focus, f"pt:{x},{y}"))
            return True

    return FakeDesk


_V58_TASK = (
    ("IfProtocolSpace", False), ("IfAutoEssence", True), ("IfAutoUseSpMedication", True),
    ("SanityTaskType", "OperatorProgression"), ("AutoEssenceSpecifiedLocation", "VFTheHub"),
)


def _make_v58_dir(*drop: str, if_sanity: bool = False) -> Path:
    root = tmpdir("v58-sanity-")
    task = {**({"IfSanity": True} if if_sanity else {}), **{k: v for k, v in _V58_TASK if k not in drop}}
    write_mas_yaml(
        root,
        scripts=[
            mas_script("s-maa", "MaaConfig", {
                "Info": {"Name": "MAA", "Path": r"D:\ark\maa"},
                "Run": {"IfCheckGameUpdate": True, "IfAutoInstallGameApk": True},
            }, users=[("u-maa", {
                "Info": {"Name": "arknights", "Status": True, "RemainedDay": -1},
                "Stage": {"Stage": "1-7", "Stage_1": "-", "Stage_2": "-", "Stage_3": "-",
                          "StageMode": "Fixed", "MedicineNumb": 0, "SeriesNumb": "0"},
                "Task": {"IfFight": True, "Annihilation": "Annihilation", "IfActivityFirst": True, "ActivityStageIndex": 1},
                "Data": {"AnnihilationCompletedWeek": "2026-W48"},
            })]),
            mas_script("s-end", "MaaEndConfig", {
                "Info": {"Name": "MaaEnd", "Path": r"D:\ark\maaend"},
                "Update": {"TakeoverEnabled": True, "Channel": "beta"},
                "Game": {"WaitTime": 60, "Path": r"D:\endfield\Endfield.exe", "LaunchMode": "Launcher",
                         "LauncherPath": r"D:\endfield\Launcher.exe", "ControllerType": "Win32-Front",
                         "SetResolution": False, "CloseOnFinish": True,
                         "RestoreDisplayType": "Window", "RestoreResolution": "Off"},
            }, users=[("u-end", {"Info": {"Name": "endfield", "IfQuickConfig": False}, "Task": task})]),
        ],
        queues=[mas_queue("q-am", {"Name": "早班", "TimeEnabled": True, "CycleEnabled": False,
                                   "AfterAccomplish": "NoAction", "StartUpMode": "Never"},
                          times=[("t1", {"Enabled": True, "Time": "2000-01-01T01:00:00Z", "Days": _ALL_DAYS})],
                          items=[("i1", {"Info": {"ScriptId": "s-end"}, "Schedule": {"Days": _ALL_DAYS}})])],
    )
    return root


_PYD_SHARED = '''\
from typing import Annotated, Literal
from pydantic import Field
ProxyStatus = Literal["未知", "成功", "失败", "维护中", "运行中"]
AnnihMode = Literal["Close", "Annihilation", "Chernobog@Annihilation", "LungmenOutskirts@Annihilation", "LungmenDowntown@Annihilation"]
class AccountNameFields(ConfigGroup):
    Name: str = Field(default="新账号", description="账号名称")
    Status: bool = Field(default=True, description="是否启用")
class AccountRunStatusFields(ConfigGroup):
    LastProxyStatus: ProxyStatus = Field(default="未知", description="上次代理状态")
class OkwwTaskFields(ConfigGroup):
    AdditionalTasks: list[Literal["Check Weekly Garden", "Auto Farm all Nightmare Nest"]] = Field(default_factory=list, description="附加任务")
    FarmNightmareNestForDailyEcho: bool = Field(default=True, description="使用梦魇巢穴完成日常声骸")
    MaterialSelection: Literal["Resonator EXP", "Weapon EXP", "Shell Credit"] = Field(default="Shell Credit", description="模拟领域材料")
    WhichTacetSuppressionToFarm: Annotated[int, Field(ge=1, le=99)] = Field(default=1, description="无音区序号")
    WhichToFarm: Literal["Tacet Suppression", "Forgery Challenge", "Simulation Challenge"] = Field(
        default="Tacet Suppression", description="每日任务体力用途（日常任务按账号覆写或绑定计划生效）")
'''
_PYD_MAA = '''\
from typing import Annotated, Literal
from pydantic import Field
from .shared import AccountNameFields, AnnihMode
class MaaUserConfig(DomainEntry):
    class InfoFields(AccountNameFields): pass
    Info: InfoFields = Field(default_factory=InfoFields)
    class StageFields(ConfigGroup):
        MedicineNumb: Annotated[int, Field(ge=0, le=9999), legacy(group="Info", name="MedicineNumb")] = Field(default=0, description="理智药数量")
        SeriesNumb: Annotated[Literal["0", "6", "5", "4", "3", "2", "1", "-1"], legacy(group="Info", name="SeriesNumb")] = Field(default="0", description="连战次数")
        Stage: Annotated[str, legacy(group="Info", name="Stage")] = Field(default="-", description="主关卡")
    Stage: StageFields = Field(default_factory=StageFields)
    class TaskFields(ConfigGroup):
        Annihilation: Annotated[AnnihMode, legacy(group="Info", name="Annihilation")] = Field(default="Annihilation", description="剿灭模式")
        IfFight: bool = Field(default=True, description="是否理智作战")
    Task: TaskFields = Field(default_factory=TaskFields)
'''
_PYD_REST = '''\
class MaaEndUserConfig(DomainEntry):
    class DataFields(AccountRunStatusFields): pass
    Data: DataFields = Field(default_factory=DataFields)
    class InfoFields(AccountNameFields): pass
    Info: InfoFields = Field(default_factory=InfoFields)
    class TaskFields(ConfigGroup):
        AutoEssenceSpecifiedLocation: str = Field(description="基质刷取指定地点", default="")
        IfAutoEssence: bool = Field(default=False, description="基质刷取")
        IfAutoUseSpMedication: bool = Field(description="应急理智加强剂", default=True)
        IfProtocolSpace: Annotated[bool, legacy(group="Task", name="IfSanity")] = Field(default=True, description="协议空间（库存保持）")
        SanityTaskType: Literal["OperatorProgression", "WeaponProgression", "CrisisDrills", "Essence"] = Field(
            description="理智任务类型", default="OperatorProgression")
    Task: TaskFields = Field(default_factory=TaskFields)
class OkwwUserConfig(DomainEntry):
    class InfoFields(AccountNameFields): pass
    Info: InfoFields = Field(default_factory=InfoFields)
    class TaskFields(OkwwTaskFields): pass
    Task: TaskFields = Field(default_factory=TaskFields)
'''


# ------------------------------------------------------------ 1. schedule, once, span, problems, session & token

def _part_preupdate_schedule_and_session():
    """Schedule window, daily dedup/corrupt-db, span, problems, mas_base, mas-api, session/token & installer guards."""
    tmp = tmpdir()
    automas = tmp / "AUTO-MAS"
    (automas / "config").mkdir(parents=True)
    os.environ.update(ARK_HISTORY_DIR=str(tmp), ARK_AUTOMAS_DIR=str(automas),
                      ARK_STATE_DIR=str(tmp / "state"), SERVERCHAN_KEY="")
    from ark_relay.core.config import SERVER_TZ, mas_base
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import automas_keeper as keeper, preupdate as P

    def write_sched(*queues):
        tmap = {"MAA": "MaaConfig", "MaaEnd": "MaaEndConfig", "OK-WW": "OkwwConfig"}
        pmap = {"MaaEnd": r"D:\ark\MaaEnd", "OK-WW": r"D:\ark\okww"}
        ql, sl = [], []
        for i, (name, t, kinds) in enumerate(queues):
            items = []
            for j, kind in enumerate(kinds):
                suid = f"s{i}{j}"
                sl.append(mas_script(suid, tmap.get(kind, "MaaConfig"),
                                     {"Info": {"Name": kind, "Path": pmap.get(kind, r"D:\MAA")}}))
                items.append((f"i{j}", {"ScriptId": suid}))
            ql.append(mas_queue(f"q{i}", {"Name": name, "TimeEnabled": True},
                                times=[("t", {"Enabled": True, "Time": t})], items=items))
        write_mas_yaml(automas, queues=ql, scripts=sl)

    at = lambda hh, mm: datetime(2026, 8, 22, hh, mm, tzinfo=SERVER_TZ)  # noqa: E731
    write_sched(("新队列", "09:00", ["MAA", "OK-WW", "MaaEnd"]), ("Evening-MAA", "21:30", ["MAA"]))
    check("wanted_today morning/evening/passed/None",
          [P.wanted_today(d_, at(h, m)) for d_, h, m in ((automas, 8, 47), (automas, 21, 22), (automas, 11, 0), (None, 8, 47))],
          [True, False, False, False])
    write_sched(("Evening-Both", "21:30", ["MAA", "OK-WW"]))
    ev_ok = P.wanted_today(automas, at(21, 22))
    write_sched(("新队列", "09:00", ["MAA", "MaaEnd"]))
    check("wanted_today evening OK-WW & explicit MaaEnd",
          (ev_ok, P.wanted_today(automas, at(8, 47)), P.wanted_today(automas, at(8, 47), kind="MaaEnd")), (True, False, True))

    # Daily dedup + retry backoff + corrupt state.db fail-closed + stale state.json ignored
    d, now = tmpdir(), datetime(2026, 8, 31, 8, 45, tzinfo=SERVER_TZ)
    check("fresh & None state_dir run", (P.should_run(d, now), P.should_run(None, now)), (True, True))
    P.mark_run(d, now, clean=True)
    check("clean same-day skips, next day runs",
          (P.should_run(d, now + timedelta(minutes=1)), P.should_run(d, now + timedelta(days=1))), (False, True))
    P.mark_run(d, now, clean=False)
    check("unclean waits RETRY_MIN",
          (P.should_run(d, now + timedelta(minutes=1)), P.should_run(d, now + timedelta(minutes=P.RETRY_MIN))),
          (False, True))
    d_db, bad_b = tmpdir(), b"not-a-valid-sqlite-database-file"
    P.mark_run(d_db, now, clean=True)
    (d_db / "state.db").write_bytes(bad_b)
    d_js = _write_files(tmpdir(), {"state.json": "{坏的"})
    StateStore(d).set("updates", "preupdate", {"day": "2026-08-31"})
    check("corrupt state.db fail-closed, stale state.json ignored, missing at runs", (
        P.should_run(d_db, now), bool(list(d_db.glob("state.db.corrupt-*"))), (d_db / "state.db").read_bytes() == bad_b,
        P.should_run(d_js, now), list(d_js.glob("state.json.corrupt-*")), (d_js / "state.json").read_text(encoding="utf-8"),
        P.should_run(d, now),
    ), (True, True, True, True, [], "{坏的", True))

    # _span, problems parameter, missing exe/version, mas_base & mas-api.py
    shape = re.compile(r"^(AUTO-MAS|OK-WW) (已|有)更新：\S+ → \S+")
    empty = tmp / "empty"
    empty.mkdir()
    p_ok, p_mas = [], []
    P.run_okww(empty, budget_s=1, problems=p_ok)
    with patched(P, MAS_WAIT_SECONDS=0, _live_version=lambda: ""):
        P.run_automas(empty, budget_s=1, problems=p_mas)
        P.run_okww(empty, budget_s=1)
        P.run_automas(empty, budget_s=1)
    os.environ["ARK_MAS_PORT"] = "39999"
    p39 = mas_base()
    os.environ.pop("ARK_MAS_PORT", None)
    check("_span, problems & mas_base", (
        P._span("v1", "v2"), P._span("v2", "v2"), P._span("", "v2"),
        all(shape.match(s) for s in (f"AUTO-MAS 有更新：{P._span('v5.5.0-beta.1', 'v5.5.0')}（安装中）",
                                     f"OK-WW 已更新：{P._span('v3.6.6-beta.1', 'v3.6.6')}")),
        all("problems" in inspect.signature(getattr(P, n)).parameters for n in ("run_automas", "run_okww")),
        len(p_ok) == 1 and "OK-WW" in p_ok[0], len(p_mas) == 1 and "没有检查更新" in p_mas[0], p39, mas_base(),
    ), ("v1 → v2", "（旧版本没读到）→ v2", "（旧版本没读到）→ v2", True, True, True, True,
        "http://127.0.0.1:39999", "http://127.0.0.1:36163"))

    spec = importlib.util.spec_from_file_location("mas_api", REPO_ROOT / "scripts" / "mac" / "mas-api.py")
    mas_api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mas_api)
    for ans, want_rc, needle in (
        ({"__status": 422, "__detail": {"detail": "field required"}}, 1, "field required"),
        ({"__status": 500, "__body": "Internal Server Error"}, 1, "Internal Server Error"),
        ({"code": 200, "data": {}}, 0, ""),
        ([{"a": 1}], 0, ""),
    ):
        mas_api.call = lambda p, b=None, method="POST", _a=ans: _a
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mas_api.main(["post", "/api/scripts/get"])
        check(f"mas-api rc={want_rc}", (rc, needle in buf.getvalue()), (want_rc, True))

    # _spawn_here console guard, token 1314 vs 5, pywin32 ImportError & _installer_running
    popens: list = []
    with patched(P, _here_in_console=lambda: False), patched(subprocess, Popen=lambda *a, **k: popens.append(a)):
        check("_spawn_here refuses outside console", (P._spawn_here(Path("x.exe"), tmp), popens), (False, []))

    calls, exe = [], tmp / "ok-ww.exe"
    exe.write_bytes(b"")
    with patched(P, _spawn_detached=lambda *a, **k: calls.append("detached") or True):
        for tok, rcon, wok, wcalls in ((False, True, False, ["task"]), (True, True, True, ["task"]),
                                       (False, False, True, ["task", "detached"])):
            calls.clear()
            with patched(P, _spawn_via_task=lambda *a, _o=tok, **k: calls.append("task") or _o):
                check(f"no pywin32 req_con={rcon} tok={tok}",
                      (P._spawn_interactive(exe, tmp, require_console=rcon, minimized=rcon), list(calls)), (wok, wcalls))
        calls.clear()
        pr_ow: list[str] = []
        with patched(P, _spawn_via_task=lambda *a, **k: calls.append("task") or False,
                     _okww_state=lambda r: ("v3.6.4", "", "", ()), _okww_stamp=lambda r: 0.0,
                     _okww_quiesce=lambda *a, **k: None, _okww_autostart=lambda r, v: True,
                     _okww_await_update=lambda *a, **k: ("", False, "", "", ()),
                     _okww_report=lambda *a, **k: None, _close=lambda *a, **k: None):
            note = P.run_okww(tmp, budget_s=1, problems=pr_ow)
        check("run_okww pywin32 missing never spawns session 0",
              (note, "detached" in calls, any("没有检查更新" in p and "拿不到控制台会话" in p for p in pr_ow)),
              ("", False, True))

    inst_res = []
    for tl in (b"auto-mas-setup.exe 1234", b"notepad.exe 99", None):
        with patched(keeper, _tasklist=lambda _t=tl: _t):
            inst_res.append(keeper._installer_running())
    check("installer_running bytes/None guard", inst_res, [True, False, None])


# ------------------------------------------------------------ 2. AUTO-MAS v5.10 preupdate, carry & boot alarms

def _part_preupdate_automas_v510():
    """AUTO-MAS v5.10 flow: semver/PEP440, domestic sources, MirrorChyan+precheck+install, errors, carry & boot alarms."""
    from ark_relay.core import texts
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands, errwatch, gameupdate, okww_overlay, preupdate as P, selfcheck

    check("semver, PEP440 & domestic-only sources", (
        P._mas_compare_versions("v5.10.0-beta.10", "v5.10.0-beta.2") > 0,
        P._mas_compare_versions("v5.10.0", "v5.10.0-beta.10") > 0,
        P._mas_compare_versions("5.10.0-beta.1", "v5.10.0-beta.1"),
        P._mas_expected_core_version("v5.10.0-beta.2"),
        len(P._MAS_PRECHECK_SOURCES) == 1 and all("cnb.cool" in u and "github" not in u.lower() for u in P._MAS_PRECHECK_SOURCES),
        hasattr(P, "_MAS_RELEASE_GITHUB"),
        all(len(u) >= 2 and all("github.com" not in x.lower() for x in u)
            and any("cnb.cool" in x for x in u) and any("data.auto-mas.top" in x for x in u)
            for s in ("CNB", "GitHub", "AutoSite")
            for u in [P._mas_download_urls_v510("v5.10.0-beta.1", "v5.10.0-beta.2", {"source": s})]),
    ), (True, True, 0, "5.10.0b2", True, False, True))

    rows = _capture(P.log, Rows())
    ALL_V510 = set(P._MAS_CORE_PATHS) | set(P._MAS_V510_UPDATE_PATHS)
    slept, now_t = [], [1000.0]
    P.time = types.SimpleNamespace(sleep=lambda s: (slept.append(s), now_t.__setitem__(0, now_t[0] + s)),
                                   monotonic=lambda: now_t[0])
    tmp = _write_files(tmpdir("mas-v510-"), {"config/frontend_config.json": json.dumps({
        "Update": {"Channel": "beta", "Source": "MirrorChyan", "ProxyAddress": "", "MirrorChyanCDK": "test-cdk"}
    })})

    # Already latest
    post_p, http_u, probs = [], [], []
    with patched(P, _live_version=lambda: "v5.10.0-beta.1", _mas_openapi_paths=lambda: set(ALL_V510),
                 _mas_post=lambda p, b=None: post_p.append(p) or (
                     {"code": 200, "data": {"Update": {"Channel": "beta", "Source": "MirrorChyan", "ProxyAddress": ""}}}
                     if p == "/api/setting/get" else {"code": 200}),
                 _mas_http_get=lambda u, *, proxy="", timeout=20: http_u.append(u) or json.dumps(
                     {"code": 0, "data": {"version_name": "v5.10.0-beta.1", "channel": "beta"}}).encode()):
        note_lat = P.run_automas(tmp, budget_s=10, problems=probs, stopping=lambda: False)
    check("v5.10 already latest", (
        slept, post_p.count("/api/update/check"),
        bool(http_u) and "channel=beta" in http_u[0] and "cdk=" not in http_u[0],
        note_lat, probs, [r for r in rows.rows if r[0] == "WARNING"],
    ), ([], 0, True, "", [], []))

    # Full v5.10 upgrade flow + ordering
    events, spawned, after_v, live, pre_body = [], [], [], ["v5.10.0-beta.1"], []

    def post_up(path, body=None):
        events.append(f"post:{path}")
        if path == "/api/setting/get":
            return {"code": 200, "data": {"Update": {"Channel": "beta", "Source": "MirrorChyan",
                                                     "ProxyAddress": "", "MirrorChyanCDK": "k123"}}}
        if path == "/api/update/precheck":
            pre_body.append((body.get("version"), body.get("python_version")))
            return {"code": 200, "status": "success", "compatible": True, "conflicts": []}
        if path == "/api/core/close":
            live[0] = ""
        return {"code": 200, "status": "success"}

    def get_up(url, *, proxy="", timeout=20):
        events.append(f"get:{url.split('?')[0]}")
        if "mirrorchyan.com" in url:
            extra = {"url": "https://dl.example/AUTO-MAS-Setup-v5.10.0-beta.2-x64.zip"} if "cdk=k123" in url else {}
            return json.dumps({"code": 0, "data": {"version_name": "v5.10.0-beta.2", "channel": "beta", **extra}}).encode()
        return {
            "pyproject.toml": b'[project]\nname = "auto-mas"\nversion = "5.10.0b2"\nrequires-python = ">=3.12"\ndependencies = ["fastapi"]\n',
            "uv.lock": b"version = 1\n",
            ".python-version": b"3.12.13\n",
        }[url.rsplit("/", 1)[-1]]

    def fake_dl(url, dest, *, proxy="", deadline, stopping=None):
        events.append(f"dl:{url}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("AUTO-MAS-Setup.exe", b"MZ-fake-installer")
        return "ok"

    probs = []
    with patched(P, _mas_post=post_up, _live_version=lambda: live[0], _mas_http_get=get_up, _mas_download_file=fake_dl,
                 _mas_spawn_installer_v510=lambda ins, r: events.append("spawn") or spawned.append((ins, r)) or True,
                 _wait_for_version=lambda w, dl, *_a: w, _mas_openapi_paths=lambda: set(ALL_V510)):
        note_up = P.run_automas(tmp, budget_s=60, problems=probs, after_update=after_v.append, stopping=lambda: False)
    check("v5.10 full upgrade ordering, payload, bytes & URL", (
        pre_body, note_up, probs, after_v,
        bool(spawned) and spawned[0][0].read_bytes() == b"MZ-fake-installer",
        events.index("post:/api/update/precheck") < events.index("post:/api/core/close") < events.index("spawn"),
        "dl:https://dl.example/AUTO-MAS-Setup-v5.10.0-beta.2-x64.zip" in events,
    ), ([("v5.10.0-beta.2", "3.12.13")], "AUTO-MAS 已更新：v5.10.0-beta.1 → v5.10.0-beta.2", [], ["v5.10.0-beta.2"], True, True, True))

    # Precheck conflict, network error, error matrix, after_update gating & OpenAPI missing endpoints
    live[0] = "v5.10.0-beta.1"
    dl_hit, sp_hit, pr_c, pr_n, ep_p = [False], [False], [], [], []
    rows.rows.clear()
    with patched(P, _live_version=lambda: live[0], _mas_http_get=get_up, _mas_openapi_paths=lambda: set(ALL_V510),
                 _mas_post=lambda p, b=None: ({"code": 200, "compatible": False, "conflicts": [{"message": "插件不兼容"}]}
                                              if p == "/api/update/precheck" else {"code": 200}),
                 _mas_download_file=lambda *a, **k: dl_hit.__setitem__(0, True) or "ok",
                 _mas_spawn_installer_v510=lambda *a, **k: sp_hit.__setitem__(0, True) or True):
        nc = P.run_automas(tmp, budget_s=60, problems=pr_c, stopping=lambda: False)
    wc = [m for lv, m in rows.rows if lv == "WARNING"]
    rows.rows.clear()
    with patched(P, _live_version=lambda: "v5.10.0-beta.1", _mas_openapi_paths=lambda: set(ALL_V510),
                 _mas_post=lambda p, b=None: {"code": 200},
                 _mas_http_get=lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("net down"))):
        nn = P.run_automas(tmp, budget_s=10, problems=pr_n, stopping=lambda: False)
    wn = [m for lv, m in rows.rows if lv == "WARNING"]
    rows.rows.clear()
    with patched(P, _mas_openapi_paths=lambda: ALL_V510 - {"/api/core/close", "/api/update/precheck"}):
        miss = P._check_mas_endpoints("v5.10.0-beta.1", problems=ep_p)
    wep = [m for lv, m in rows.rows if lv == "WARNING"]
    check("precheck conflict, net error & OpenAPI missing paths", (
        (nc, dl_hit[0], sp_hit[0], len(pr_c) == 1 and "插件兼容预检没通过" in pr_c[0], bool(wc) and not texts.plain(wc[0])),
        (nn, len(pr_n) == 1 and "没有检查更新" in pr_n[0], bool(wn) and not texts.plain(wn[0])),
        sorted(miss or []), len(ep_p) == 1 and "/api/core/close" in ep_p[0] and "/api/update/precheck" in ep_p[0],
        bool(wep) and not texts.plain(wep[0]),
    ), (("", False, False, True, True), ("", True, True), ["/api/core/close", "/api/update/precheck"], True, True))

    for lbl, rel, dl, sp, sub in (
        ("empty version", {"version_name": ""}, "ok", True, "没有检查更新"),
        ("already current", {"version_name": "v5.10.0"}, "ok", True, None),
        ("download error", {"version_name": "v5.10.1"}, "error", True, "下载失败"),
        ("download timeout", {"version_name": "v5.10.1"}, "timeout", True, "没下完"),
        ("spawn fail", {"version_name": "v5.10.1"}, "ok", False, "安装程序没能启动"),
    ):
        waits, pr_e, au = [], [], []
        with _v510_stubs(P, _wait_for_version=lambda w, dl_, *_a: waits.append(w) or "v5.10.0",
                         _mas_query_mirrorchyan=lambda v, s, purpose="check", _r=rel: _r,
                         _mas_download_file=lambda u, d, _dl=dl, **kw: _dl,
                         _mas_spawn_installer_v510=lambda ins, r, _sp=sp: _sp):
            ne = P.run_automas(tmp, budget_s=1, problems=pr_e, after_update=au.append, stopping=lambda: False)
        check(f"v5.10 {lbl}", (ne, waits, au, (len(pr_e) == 1 and sub in pr_e[0]) if sub else pr_e == []),
              ("", [], [], True))

    # v5.10.0-beta.4 Rust installer: closes Electron app tree, uses /VERYSILENT, cleans lock & revives on miss
    term_calls, spawn_calls = [], []
    with patched(P, _mas_post=lambda p, b=None: {"code": 200}, _live_version=lambda: ""), \
         patched(P.winproc, terminate_by_name=lambda names, **kw: term_calls.append((tuple(names), kw.get("tree"))) or (True, "")):
        P._mas_close_backend(lambda: False)
    with patched(P, _mas_post=lambda p, b=None: (_ for _ in ()).throw(OSError("down")), _live_version=lambda: ""), \
         patched(P.winproc, terminate_by_name=lambda names, **kw: term_calls.append((tuple(names), kw.get("tree"))) or (True, "")):
        P._mas_close_backend(lambda: False)
    with patched(P, _spawn_interactive=lambda exe, cwd, args=(), **kw: spawn_calls.append((exe, args, kw)) or True):
        P._mas_spawn_installer_v510(tmp / "AUTO-MAS-Setup.exe", tmp)
    rec_root = tmp / "recover_mas"
    rec_root.mkdir(exist_ok=True)
    (rec_root / "AUTO-MAS.exe").write_bytes(b"MZ")
    (rec_root / ".auto-mas-install.lock").write_bytes(b"")
    rec_terms, rec_spawns = [], []
    with patched(P, _live_version=lambda: "",
                 _spawn_interactive=lambda exe, cwd, args=(), **kw: rec_spawns.append((exe.name, args)) or True), \
         patched(P.winproc,
                 terminate_by_name=lambda names, **kw: rec_terms.append(tuple(names)) or (True, ""),
                 any_running=lambda names: (P.winproc.ProcState.GONE, set())):
        P._mas_recover_after_install_miss(rec_root)
    check("v5.10.0-beta.4 close Electron tree, /VERYSILENT & recovery", (
        term_calls,
        "/VERYSILENT" in spawn_calls[0][1] and "/SILENT" not in spawn_calls[0][1],
        f"/DIR={tmp}" in spawn_calls[0][1],
        rec_terms,
        not (rec_root / ".auto-mas-install.lock").exists(),
        rec_spawns,
    ), (
        [(("AUTO-MAS.exe", "auto-mas-runtime.exe", "AUTO-MAS-Setup.exe"), True)] * 2,
        True,
        True,
        [("AUTO-MAS-Setup.exe",)],
        True,
        [("AUTO-MAS.exe", ("--auto-start",))],
    ))

    # v5.10.0-beta.4 /VERYSILENT installer exits without launching AUTO-MAS.exe: relaunch immediately after exit
    auto_root = tmp / "autolaunch_mas"
    auto_root.mkdir(exist_ok=True)
    (auto_root / "AUTO-MAS.exe").write_bytes(b"MZ")
    (auto_root / ".auto-mas-install.lock").write_bytes(b"")
    auto_py = auto_root / "runtime" / "environment" / "python" / "cpython-3.12.13-windows-x86_64-none"
    (auto_py / "Lib").mkdir(parents=True, exist_ok=True)
    auto_sp = auto_root / "runtime" / "environment" / "venv" / "Lib" / "site-packages"
    auto_sp.mkdir(parents=True, exist_ok=True)
    (auto_root / "runtime" / "environment" / "venv" / "pyvenv.cfg").write_text(f"home = {auto_py}\n", encoding="utf-8")
    (auto_sp / "zz_automas_job_fix.pth").write_bytes(b"import zz_automas_job_fix\n")
    # Simulate stale dead-PID runtime-state/backend.json left behind after forced kill (HTTP 409 on /api/core/close)
    auto_rs = auto_root / "runtime-state"
    auto_rs.mkdir(parents=True, exist_ok=True)
    stale_bj = auto_rs / "backend.json"
    stale_bj.write_text('{"pid": 23716, "command": "backend supervise", "stage": "backend.run"}', encoding="utf-8")
    setup_seq = iter([P.winproc.ProcState.ALIVE, P.winproc.ProcState.GONE, P.winproc.ProcState.GONE])
    auto_spawns = []

    def fake_any_running(names):
        if P._MAS_SETUP_EXE in names:
            return (next(setup_seq, P.winproc.ProcState.GONE), set())
        return (P.winproc.ProcState.GONE, set())

    with patched(P, _live_version=lambda: "",
                 _spawn_interactive=lambda exe, cwd, args=(), **kw: auto_spawns.append((exe.name, args)) or True), \
         patched(P.winproc, any_running=fake_any_running, pid_state=lambda pid: P.winproc.ProcState.GONE):
        P._mas_ensure_started_after_install(auto_root, now_t[0] + 60.0, lambda: False)
    check("v5.10.0-beta.4 relaunch AUTO-MAS immediately after silent setup exits, clean legacy pth & stale backend.json", (
        auto_spawns,
        not (auto_root / ".auto-mas-install.lock").exists(),
        not stale_bj.exists(),
        not (auto_sp / "zz_automas_job_fix.pth").exists(),
        (auto_py / "Lib" / "sitecustomize.py").is_file(),
    ), (
        [("AUTO-MAS.exe", ("--auto-start",))],
        True,
        True,
        True,
        True,
    ))

    # Recovery when Electron stays ALIVE stuck on needs_repair (BACKEND_EXIT_UNCONFIRMED)
    stuck_root = tmp / "stuck_repair_mas"
    stuck_root.mkdir(exist_ok=True)
    (stuck_root / "AUTO-MAS.exe").write_bytes(b"MZ")
    (stuck_root / "runtime-state" / "operations").mkdir(parents=True, exist_ok=True)
    stuck_bj = stuck_root / "runtime-state" / "backend.json"
    stuck_bj.write_text('{"pid": 23716, "stage": "backend.run"}', encoding="utf-8")
    (stuck_root / "runtime-state" / "operations" / "active.json").write_text(
        '{"status": "needs_repair", "failedStage": "backup-quiescent", "code": "BACKEND_EXIT_UNCONFIRMED"}',
        encoding="utf-8",
    )
    stuck_terms, stuck_spawns = [], []
    with patched(P, _live_version=lambda: "",
                 _spawn_interactive=lambda exe, cwd, args=(), **kw: stuck_spawns.append((exe.name, args)) or True), \
         patched(P.winproc,
                 terminate_by_name=lambda names, **kw: stuck_terms.append(tuple(names)) or (True, ""),
                 any_running=lambda names: (P.winproc.ProcState.ALIVE, {"AUTO-MAS.exe"}) if "AUTO-MAS.exe" in names else (P.winproc.ProcState.GONE, set()),
                 pid_state=lambda pid: P.winproc.ProcState.GONE):
        P._mas_recover_after_install_miss(stuck_root)
    check("v5.10 recovery revives Electron stuck ALIVE in needs_repair & clears stale backend.json", (
        not stuck_bj.exists(),
        ("AUTO-MAS.exe", "auto-mas-runtime.exe") in stuck_terms,
        stuck_spawns,
    ), (True, True, [("AUTO-MAS.exe", ("--auto-start",))]))

    # _wait_for_version auto-recovers ONCE if the newly installed v5.10+ hits needs_repair with dead runtime
    import boot_stages as _bs_wv
    wv_root = tmp / "wv_repair_mas"
    (wv_root / "runtime-state" / "operations").mkdir(parents=True, exist_ok=True)
    (wv_root / "runtime-state" / "operations" / "active.json").write_text(
        '{"status": "needs_repair", "failedStage": "backup-quiescent", "code": "BACKEND_EXIT_UNCONFIRMED"}',
        encoding="utf-8",
    )
    wv_revives, wv_polls = [], [0]
    old_wv_env = os.environ.get("ARK_AUTOMAS_DIR")
    os.environ["ARK_AUTOMAS_DIR"] = str(wv_root)
    try:
        def _fake_live():
            wv_polls[0] += 1
            return "v5.10.0-beta.5" if wv_revives else ""
        with patched(P, _live_version=_fake_live), \
             patched(P.winproc, any_running=lambda names: (P.winproc.ProcState.GONE, set())), \
             patched(_bs_wv, _revive_automas=lambda: wv_revives.append(1)):
            got_wv = P._wait_for_version("v5.10.0-beta.5", now_t[0] + 60.0, lambda: False)
    finally:
        if old_wv_env is None:
            os.environ.pop("ARK_AUTOMAS_DIR", None)
        else:
            os.environ["ARK_AUTOMAS_DIR"] = old_wv_env
    check("_wait_for_version auto-revives once on needs_repair & catches new version",
          (got_wv, len(wv_revives)), ("v5.10.0-beta.5", 1))

    # carry across _once_more + boot_stages._stage_preupdate & _stage_gameupdate
    _stub_win32(*WIN32_COM)
    import app_main
    import boot_stages
    lg_rows = Rows()
    lg = logging.getLogger("ark.test_preupdate")
    lg.handlers[:] = [lg_rows]
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    boot_stages._seconds_to_next_queue = lambda d, n: 3600.0
    boot_stages._stop_requested = lambda: False

    def run_carry(lands, carry=True):
        st, pr, after, box = {"ins": False, "w": False}, [], [], {}
        lg_rows.rows.clear()
        with _v510_stubs(P, _live_version=lambda: "v5.10.1" if lands and st["ins"] and st["w"] else "v5.10.0",
                         _wait_for_version=lambda w, dl, stopping=None: (st.__setitem__("w", st["ins"]), "v5.10.0")[1],
                         _mas_spawn_installer_v510=lambda ins, r: st.__setitem__("ins", True) or True):
            out = boot_stages._once_more(
                types.SimpleNamespace(automas_dir="x"), lg, "AUTO-MAS", 1.0, pr,
                lambda p: P.run_automas(Path("x"), budget_s=1.0, problems=p, after_update=after.append,
                                        stopping=lambda: False, **({"carry": box} if carry else {})),
            )
        return out, pr, after, [lv for lv, _ in lg_rows.rows if lv != "INFO"]

    o1, p1, a1, ni1 = run_carry(True, True)
    o2, p2, a2, _ = run_carry(False, True)
    o3, _, a3, _ = run_carry(True, False)
    check("carry across _once_more",
          (o1, a1, p1, ni1, o2.endswith("（安装已启动，还没确认装成）"), a2, len(p2),
           o3.endswith("（安装已启动，还没确认装成）"), a3),
          ("AUTO-MAS 已更新：v5.10.0 → v5.10.1", ["v5.10.1"], [], [], True, [], 1, True, []))

    ark_log = logging.getLogger(errwatch.ARK)
    rec, svc_log, marks = _capture(ark_log, _LogGrab()), ark_log.getChild("service"), []
    no_v = "OK-WW 预更新：拿不到控制台会话，**没有检查更新**"
    cfg = types.SimpleNamespace(automas_dir=None, maaend_dir=Path("maaend"), okww_dir=Path("okww"), state_dir=None)
    boot_stages.ensure_automas = commands.mas_up = P.wanted_today = P.should_run = lambda *a, **k: True
    boot_stages._revive_automas = lambda: None
    P.mark_run = lambda sd, n, clean: marks.append(clean)
    gameupdate.maaend_reenable_if_updated = okww_overlay.drift_line = lambda *a, **k: ""

    def scripted(ans, calls, hook_ver=None):
        def fn(*a, problems=None, after_update=None, **k):
            calls.append(1)
            n_ = ans.pop(0) if ans else None
            if n_:
                problems.append(n_)
                return ""
            if hook_ver and after_update:
                after_update(hook_ver)
            return ""
        return fn

    def run_stage(oa, ma=(), left=3600.0, hook_ver=None):
        rec.records.clear()
        marks.clear()
        calls = {"automas": [], "okww": []}
        with patched(P, run_automas=scripted(list(ma), calls["automas"], hook_ver),
                     run_okww=scripted(list(oa), calls["okww"])), \
             patched(boot_stages, _seconds_to_next_queue=lambda d, n: left):
            notes = Notes5()
            boot_stages._stage_preupdate(cfg, notes, svc_log)
        return notes, {k: len(v) for k, v in calls.items()}

    for lbl, oa, ma, left, wc, wm, wa, wh, wl in (
        ("OK-WW healed", [no_v, None], (), 3600.0, {"automas": 1, "okww": 2}, [True], 0, 1, 0),
        ("OK-WW fail x2", [no_v, no_v], (), 3600.0, {"automas": 1, "okww": 2}, [False], 1, 0, 1),
        ("too close 120s", [no_v, None], (), 120.0, {"automas": 1, "okww": 1}, [False], 1, 0, 1),
        ("AUTO-MAS healed", [None], ["AUTO-MAS 预更新：后端 180 秒内没起来，**没有检查更新**"], 3600.0,
         {"automas": 2, "okww": 1}, [True], 0, 1, 0),
    ):
        notes, calls = run_stage(oa, ma, left)
        got = [(t, b, a) for t, b, a in notes.sent if "没能确认" in t]
        healed = [r for r in rec.records if r.levelno == logging.INFO and "再试一次给出了结论" in r.getMessage()]
        warns = [r for r in rec.records if r.levelno == logging.WARNING]
        alert_ok = (bool(got) and got[0][0] == "⚠️ 预更新没能确认（1 项）" and got[0][2]
                    and route_of(got[0][0], alert=True) == "group"
                    and "队列照常跑，明日方舟、终末地、鸣潮开跑时自己会查" in got[0][1]
                    and getattr(warns[0], errwatch.PUSHED, False)) if wa else True
        check(f"_stage_preupdate {lbl}", (
            calls, marks, len(got), len(healed), len(warns), [r for r in rec.records if r.levelno >= logging.ERROR],
            all(not texts.plain(errwatch.first_line(r)) for r in healed), alert_ok,
        ), (wc, wm, wa, wh, wl, [], True, True))

    hooked: list[str] = []
    with patched(selfcheck, report_contract=lambda c, n, v, lg_=None: hooked.append(v)), \
         patched(boot_stages, _endfield_launch=lambda *a, **k: None, _stage_automas_jobfix=lambda *a, **k: None):
        _, calls_ok = run_stage([None], hook_ver="v5.10.1")
    rec.records.clear()
    with patched(gameupdate, should_run=lambda *a, **k: True,
                 boot_check=lambda cfg, budget_s, now: ([], ["终末地：启动器没响应，没能确认有没有新版本"]),
                 mark_run=lambda *a, **k: None), patched(boot_stages, _boot_stamp=lambda n: "x"):
        notes_g = Notes5()
        boot_stages._stage_gameupdate(cfg, notes_g, svc_log)
    wg = [r for r in rec.records if r.levelno == logging.WARNING and "游戏更新有 1 项没能确认" in r.getMessage()]
    check("after_update hook & _stage_gameupdate alarm", (
        calls_ok, hooked, [(t, a) for t, _, a in notes_g.sent], route_of(notes_g.sent[0][0], alert=True),
        [getattr(r, errwatch.PUSHED, False) for r in wg], [r for r in rec.records if r.levelno >= logging.ERROR],
        any(b in texts.preupdate_unconfirmed_tail() for b in ("机器跑的还是原来的版本", "不用管")),
    ), ({"automas": 1, "okww": 1}, ["v5.10.1"], [("⚠️ 游戏更新没能确认（1 项）", True)], "group", [True], [], False))


# ------------------------------------------------------------ 3. OK-WW preupdate, deps & overlay contract

def _part_preupdate_okww_and_deps():
    """OK-WW autostart guard, wait/stop/memo recovery, Python dep healing & okww_overlay contract probe."""
    from ark_relay.core import texts
    from ark_relay.features import okww_overlay as ov, preupdate as m

    AUTO = "Auto Start Game When App Starts"
    cfg_f = lambda d: d / "data" / "apps" / "ok-ww" / "working" / "configs" / "Basic Options.json"  # noqa: E731
    basic = lambda d: json.loads(cfg_f(d).read_text(encoding="utf-8"))  # noqa: E731
    set_sw = lambda d, v: cfg_f(d).write_text(json.dumps({**basic(d), AUTO: v}), encoding="utf-8")  # noqa: E731

    def app(d: Path, ver: str, state: str = "idle", avail=None):
        extra = {"available_versions": avail} if avail is not None else {}
        (d / "data" / "apps" / "ok-ww" / "app.json").write_text(
            json.dumps({"current_version": ver, "update_state": state, "update_error": None, **extra}), encoding="utf-8"
        )

    def make(root: Path, autostart=True, exe=False):
        d = root / "okww"
        _write_files(d, {
            "data/apps/ok-ww/working/configs/Basic Options.json": json.dumps(
                {AUTO: autostart, "Mute Game while in Background": True, "Use DirectML": "Yes"}
            ),
            **({"ok-ww.exe": ""} if exe else {}),
        })
        app(d, "v3.6.4")
        return d

    def fast(now, sleep=None, before=None):
        real = m._okww_await_update
        def _await(*a, **kw):
            if before:
                before()
            now[0] = 0.0
            return real(*a, sleep=sleep or (lambda s: now.__setitem__(0, now[0] + s)), clock=lambda: now[0], **kw)
        return _await

    def quiet(**over):
        return patched(m, **{"_okww_quiesce": lambda *a, **kw: None, "_okww_close": lambda *a, **kw: [],
                             "_close": lambda e: None, "_spawn_interactive": lambda *a, **kw: True, **over})

    def recording(order, sp_kw=None, **over):
        def _sp(*a, **kw):
            order.append("spawn")
            if sp_kw is not None:
                sp_kw.append(kw)
            return True
        return quiet(_okww_quiesce=lambda *a, **kw: order.append("quiesce"),
                     _okww_close=lambda *a, **kw: order.append("closed") or [],
                     _close=lambda e: order.append("close"),
                     _okww_timeout_shot=lambda: order.append("shot") or Path("t.png"),
                     _spawn_interactive=_sp, **over)

    # 1. Switch toggle, await/report, timeout shot
    root = tmpdir()
    d, bad = make(root), root / "bad"
    (bad / "data" / "apps" / "ok-ww" / "working" / "configs").mkdir(parents=True)
    check("autostart switch, _okww_state & missing exe safe", (
        m._okww_autostart(d, False), basic(d)[AUTO], basic(d)["Mute Game while in Background"], basic(d)["Use DirectML"],
        (m._okww_autostart(d, True), basic(d)[AUTO])[1], m._okww_state(d)[:3], isinstance(m._okww_state(d)[3], tuple),
        m._okww_autostart(bad, False), m.run_okww(d, budget_s=1), basic(d)[AUTO], m.run_okww(None),
        m.OKWW_MIN_WAIT_SECONDS >= 40,
    ), (True, False, True, "Yes", True, ("v3.6.4", "idle", ""), True, None, "", True, "", True))

    d_dl = make(root / "dl", exe=True)
    app(d_dl, "v3.7.3", "downloading", ["v3.7.4", "v3.7.3"])
    dl_rows = _capture(m.log, Rows())
    m.log.propagate = False
    now = [0.0]
    out_dl = fast(now)(d_dl, 240, "v3.7.3", ("v3.7.3",), m._okww_stamp(d_dl))
    t_dl = now[0]
    app(d_dl, "v3.7.3")
    out_id = fast(now)(d_dl, 240, "v3.7.3", (), m._okww_stamp(d_dl) - 10)
    pr_dl, pr_ok, pr_un, taken = [], [], [], []
    m._okww_report(pr_dl, 240, "v3.7.3", ("v3.7.4",), "", True, "", "downloading", Path("shot.png"))
    m._okww_report(pr_ok, 240, "v3.7.3", ("v3.7.3",), "", True, "", "", None)
    m._okww_report(pr_un, 240, "v3.7.3", (), "", False, "", "", None)
    dl_warns = [lv for lv, _ in dl_rows.rows if lv != "INFO"]
    os.environ["ARK_STATE_DIR"] = str(root / "state")
    shot = m._okww_timeout_shot(lambda o: taken.append(o) or True)
    os.environ.pop("ARK_STATE_DIR", None)
    check("await/report downloading, idle, unchecked & timeout shot", (
        out_dl, t_dl >= 240, out_id, now[0] >= m.OKWW_MIN_WAIT_SECONDS, dl_warns,
        len(pr_dl) == 1 and all(s in pr_dl[0] for s in ("还在「downloading」", "没更新完", "不是「无需更新」", "shot.png")),
        pr_ok, len(pr_un) == 1 and "无法确认是否检查过更新" in pr_un[0],
        shot is not None and shot.parent == root / "state" / "preupdate" and taken == [shot],
        m._okww_timeout_shot(lambda o: False), m._okww_timeout_shot(lambda o: 1 / 0),
    ), (("", True, "", "downloading", ("v3.7.4", "v3.7.3")), True, ("", True, "", "", ()), True, [],
        True, [], True, True, None, None))

    # 2. run_okww ordering, exception cleanup, restore-fail WARNING, baseline unknown & newer listed
    order, sp_kw = [], []
    with recording(order, sp_kw, _okww_await_update=lambda *a, **kw: ("", True, "", "downloading", ()),
                   ensure_okww_deps=lambda *a, **kw: order.append("deps") or ""):
        pr_s: list[str] = []
        o_main = (m.run_okww(d_dl, budget_s=240, problems=pr_s), ["没更新完" in p for p in pr_s], list(order),
                  basic(d_dl)[AUTO], sp_kw[0].get("require_console") is True and sp_kw[0].get("minimized") is True)
        skips = []
        for step, over in (("close", {"_spawn_interactive": lambda *a, **kw: order.append("spawn") or False}),
                           ("shot", {"_okww_await_update": lambda *a, **kw: ("", True, "", "", ())})):
            order.clear()
            with patched(m, **over):
                m.run_okww(d_dl, budget_s=240, problems=[])
            skips.append(step in order)
        order.clear()
        real_set = m._okww_autostart
        with patched(m, _okww_autostart=lambda r_, v: order.append(f"set {v}") or real_set(r_, v),
                     _okww_await_update=lambda *a, **kw: 1 / 0):
            err_exc = _raised(m.run_okww, d_dl, budget_s=240, problems=[])
        o_exc, sw_exc = list(order), basic(d_dl)[AUTO]
        grabbed, calls = Grab2(), []
        m.log.addHandler(grabbed)
        with patched(m, _okww_autostart=lambda r_, v: (calls.append(v), True if len(calls) == 1 else None)[1],
                     _okww_await_update=lambda *a, **kw: ("", True, "", "", ())):
            m.run_okww(d_dl, budget_s=240, problems=[])
        m.log.removeHandler(grabbed)
    d_nb, d_nw = make(root / "nobase", exe=True), make(root / "newer", exe=True)
    app(d_nb, "v3.7.4")
    app(d_nw, "v3.7.3", avail=["v3.7.3"])
    reads, real_st, pr_nb, pr_nw = [], m._okww_state, [], []
    with quiet(_okww_await_update=fast(now),
               _okww_state=lambda r: (reads.append(1), ("", "", "", ()) if len(reads) == 1 else real_st(r))[1]):
        g_nb = m.run_okww(d_nb, budget_s=240, problems=pr_nb)
    def _tick_nw(s):
        if now[0] == 0.0:
            app(d_nw, "v3.7.3", avail=["v3.7.4", "v3.7.3"])
        now[0] += s
    with quiet(_okww_await_update=fast(now, sleep=_tick_nw)):
        g_nw = m.run_okww(d_nw, budget_s=240, problems=pr_nw)
    check("run_okww ordering, exception cleanup, restore-fail, nobase & newer", (
        o_main, skips, err_exc.startswith("ZeroDivisionError"), o_exc, sw_exc,
        [lv for lv, msg in grabbed.recs if "自动开游戏" in msg and "没能改回" in msg],
        fast(now)(d_nb, 240, "", (), m._okww_stamp(d_nb) - 10)[0], g_nb,
        any("版本号" in p and "没法比对" in p and "v3.7.4" in p for p in pr_nb),
        g_nw, any("查到有 v3.7.4" in p and "没装上" in p and "v3.7.3" in p for p in pr_nw),
    ), (("", [True], ["quiesce", "spawn", "shot", "close", "closed", "deps"], True, True), [False, False], True,
        ["quiesce", "set False", "spawn", "close", "closed", "deps", "set True"], True, [logging.WARNING],
        "", "", True, "", True))

    # 3. Stop mid-wait & AUTOSTART_MEMO recovery
    stop_after = lambda n: (lambda a=[0]: (a.__setitem__(0, a[0] + 1), a[0] > n)[1])  # noqa: E731
    d_st, state = make(root / "stop", exe=True), root / "stop-state"
    memo, seen = state / m.AUTOSTART_MEMO, {}
    out_sp = fast(now)(d_st, 240, "v3.6.4", (), m._okww_stamp(d_st), stopping=stop_after(1))
    t_sp = now[0]
    order.clear()
    with recording(order, _okww_await_update=fast(now, before=lambda: seen.update(
            sw=basic(d_st)[AUTO], memo=json.loads(memo.read_text(encoding="utf-8"))["was"] if memo.exists() else None))):
        pr_st: list[str] = []
        g_st = m.run_okww(d_st, budget_s=240, problems=pr_st, state_dir=state, stopping=stop_after(3))
        o_st, t_st = list(order), now[0]
        order.clear()
        g_alr = m.run_okww(d_st, budget_s=240, problems=pr_st, state_dir=state, stopping=lambda: True)
        o_alr, flag = list(order), []
        order.clear()
        with patched(m, _okww_quiesce=lambda *a, **kw: order.append("quiesce") or flag.append(1)):
            g_q = m.run_okww(d_st, budget_s=240, problems=pr_st, state_dir=state, stopping=lambda: bool(flag))
        o_q = list(order)
        set_sw(d_st, False)
        _write_files(state, {m.AUTOSTART_MEMO: json.dumps({"was": True})})
        with patched(m, _okww_await_update=lambda *a, **kw: ("", True, "", "", ())):
            m.run_okww(d_st, budget_s=240, problems=[], state_dir=state, stopping=lambda: False)
            c_rec = (basic(d_st)[AUTO], memo.exists())
            with patched(m, _okww_close=lambda *a, **kw: ["ok-ww.exe"]):
                m.run_okww(d_st, budget_s=240, problems=[], state_dir=state, stopping=lambda: False)
            c_alive = (basic(d_st)[AUTO], memo.exists())
    c_on = (m.restore_autostart_leftover(d_st, state, pids=lambda: []), memo.exists())
    set_sw(d_st, False)
    memo.write_text(json.dumps({"was": True}), encoding="utf-8")
    c_held = (m.restore_autostart_leftover(d_st, state, pids=lambda: [4242]), basic(d_st)[AUTO],
              m.restore_autostart_leftover(d_st, state, pids=lambda: None), memo.exists())
    ln_b = m.restore_autostart_leftover(d_st, state, pids=lambda: [])
    check("stop mid-wait & AUTOSTART_MEMO recovery", (
        (t_sp, out_sp[2], out_sp[3]), (g_st, pr_st, t_st, o_st, seen, basic(d_st)[AUTO]), (g_alr, o_alr, g_q, o_q),
        c_rec, c_alive, c_on, c_held,
        (basic(d_st)[AUTO], memo.exists(), "放回" in ln_b, texts.plain(ln_b),
         m.restore_autostart_leftover(d_st, state, pids=lambda: 1 / 0)),
    ), ((6.0, "", ""), ("", [], 6.0, ["quiesce", "spawn", "close", "quiesce"], {"sw": False, "memo": True}, True),
        ("", [], "", ["quiesce"]), (True, False), (True, True), ("", False), ("", False, "", True),
        (True, False, True, [], "")))

    # 4. ensure_okww_deps, live _DEPS_PROBE, worst_case_seconds & okww_overlay contracts
    rows = _capture(m.log, Rows())
    m.log.propagate = False
    py_rel, wk_rel = "/".join(m._OKWW_PYTHON), "/".join(m._OKWW_WORKING)
    mk_deps = lambda reqs=None: _write_files(
        tmpdir(), {py_rel: "", **({f"{wk_rel}/requirements.txt": reqs} if reqs is not None else {})}
    )  # noqa: E731

    class _Sub:
        def __init__(self, *p, rc=0, err=None):
            self.p, self.rc, self.err, self.calls = list(p), rc, err, []

        def __call__(self, args, **kw):
            self.calls.append(list(args))
            if args[1:3] == ["-m", "pip"]:
                return types.SimpleNamespace(returncode=self.rc, stdout=b"", stderr=b"")
            if self.err:
                raise self.err
            return types.SimpleNamespace(returncode=0, stdout=(self.p.pop(0) if self.p else "").encode(), stderr=b"")

        def pips(self):
            return [c[c.index("install") + 1:] for c in self.calls if c[1:3] == ["-m", "pip"]]

    REQ = "# a\nok-script[ocr,qt]==3.0.3\nopencv-python==4.12.0.88\npywin32==311\nonnxocr-ppocrv5>=0.0.20\n"
    FLG = ["-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--disable-pip-version-check", "--no-input"]
    REAL_REQ = (fx_dir(HERE, "gamesim") / "upstream" / "okww-v3.7.14-beta.2" / "requirements.txt.txt").read_text(encoding="utf-8")
    pins = m._okww_pins(mk_deps(REAL_REQ).joinpath(*m._OKWW_WORKING))
    for lbl, sub, w_out, w_pips, w_pr, w_lv in (
        ("all ok", _Sub(""), "", [], None, []),
        ("packaging", _Sub("MODULE packaging\n", ""), "OK-WW 缺的 Python 包已补装：packaging", [FLG + ["packaging"]], None, []),
        ("req dists", _Sub("DIST opencv-python\nDIST pywin32\nDIST onnxocr-ppocrv5\nMODULE cv2\n", ""), "opencv-python",
         [FLG + ["opencv-python==4.12.0.88", "pywin32==311", "onnxocr-ppocrv5>=0.0.20"]], None, []),
        ("unmapped yaml", _Sub("MODULE yaml\n"), "", [], "依赖清单里没有", []),
        ("pip fail", _Sub("MODULE packaging\n", "MODULE packaging\n", rc=1), "", [FLG + ["packaging"]], "自动补装没成", []),
        ("timeout", _Sub(err=subprocess.TimeoutExpired("python", m.PWSH_GUARD_S)), "", [], "没能核对", []),
    ):
        rows.rows.clear()
        pr_d: list[str] = []
        od = m.ensure_okww_deps(mk_deps(REQ), pr_d, run=sub)
        check(f"deps {lbl}", (w_out in od if w_out else od == "", sub.pips(),
                              any(w_pr in x for x in pr_d) if w_pr else pr_d == [],
                              [lv for lv, _ in rows.rows if lv != "INFO"],
                              (any("已自动补装" in msg for lv, msg in rows.rows if lv == "INFO") if w_out else True)),
              (True, w_pips, True, w_lv, True))

    w = _write_files(tmpdir(), {
        "requirements.txt": "ark-fake-dist>=1\nno-such-dist-for-ark-test==1.0\n",
        "ark_fake_dist-1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: ark-fake-dist\nVersion: 1.0\n",
        "config.py": "", "ok/__init__.py": "", "ok/core/__init__.py": "",
        "ok/core/plugins.py": "import no_such_module_for_ark_test\n",
    })
    l1 = set(subprocess.run([sys.executable, "-c", m._DEPS_PROBE], cwd=str(w),
                            capture_output=True, timeout=60).stdout.decode("utf-8", "replace").splitlines()) - {""}
    (w / "ok" / "core" / "plugins.py").unlink()
    l2 = subprocess.run([sys.executable, "-c", m._DEPS_PROBE], cwd=str(w),
                        capture_output=True, timeout=60).stdout.decode("utf-8", "replace").splitlines()
    with patched(m, okww_close_max_seconds=lambda: 0.0):
        wc0 = m.worst_case_seconds()
        with patched(m, PWSH_GUARD_S=m.PWSH_GUARD_S + 10):
            wc_d = m.worst_case_seconds() - wc0
    check("_okww_pins, live _DEPS_PROBE & worst_case_seconds", (
        pins.get("onnxocr-ppocrv5"), pins.get("ok-script"), [k for k in pins if any(c in k for c in "=<>!~[ ;")],
        m._okww_pins(mk_deps('pywin32==311 ; sys_platform == "win32"\n').joinpath(*m._OKWW_WORKING)),
        m.ensure_okww_deps(tmpdir(), [], run=_Sub()),
        "DIST no-such-dist-for-ark-test" in l1 and not any(x.startswith("DIST ark-fake-dist") for x in l1),
        "MODULE no_such_module_for_ark_test" in l1 and not ({"MODULE config", "MODULE ok"} & l1),
        any(x.startswith("MODULE ok") for x in l2), wc_d,
    ), ("onnxocr-ppocrv5>=0.0.20", "ok-script[ocr,qt]==2.0.22", [], {"pywin32": "pywin32==311"}, "", True, True, False, 80.0))

    inst = fx_dir(HERE, "gamesim") / "upstream" / "okww-v3.7.14-beta.2" / "src" / "task"
    daily = (fx_dir(HERE, "gamesim") / "upstream" / "okww-v3.8.18" / "src" / "task" / "DailyTask.py.txt").read_text(encoding="utf-8")
    nest = (inst / "NightmareNestTask.py.txt").read_text(encoding="utf-8")
    src_pfx = "/".join(ov._SRC)
    base_files = {f"{src_pfx}/{f.name[:-4]}": f.read_text(encoding="utf-8") for f in inst.glob("*.py.txt")}
    def okww_src(dt=None, nt=None):
        extra = {}
        if dt is not None:
            extra[f"{src_pfx}/DailyTask.py"] = dt
        if nt is not None:
            extra[f"{src_pfx}/NightmareNestTask.py"] = nt
        return _write_files(tmpdir(), {**base_files, **extra})
    specs, b_ov = ov.contracts(), okww_src(daily)
    cls_ov = ov._classes(b_ov.joinpath(*ov._SRC))
    words = re.sub(r"self\.tr\(('[^']*')\)", r"\1", daily).replace("    def claim_daily(self):\n", "    def claim_daily(self):\n        # c\n", 1)
    sh_r, sh_s = okww_src(daily, nest.replace("0.35, 0.25, 1, 0.96", "0.35, 0.28, 1, 0.96")), tmpdir()
    ln_sh = ov.drift_line(sh_r, sh_s)
    check("okww_overlay 6 contracts, wording & adaptable OCR shift", (
        sorted(specs), all(ov._check_one_contract(cls_ov, k, v) is None for k, v in specs.items()),
        ov.drift(b_ov), ov.drift_line(b_ov, tmpdir()), ov.drift(okww_src(words)), ov.drift_line(okww_src(words), tmpdir()),
        [(x["what"], x["adapt"], x["got"]) for x in ov.drift(sh_r)], texts.plain(ln_sh),
        "按新版适配" in ln_sh and "对不上" not in ln_sh and texts.patches(1, [ln_sh]).startswith("🩹"),
        ov.drift_line(sh_r, sh_s),
    ), (sorted(["BaseWWTask.get_stamina", "DailyTask.claim_battle_pass", "DailyTask.claim_daily",
                "DailyTask.get_total_daily_points", "FarmEchoTask.click_team_challenge", "NightmareNestTask.find_nest"]),
        True, [], "", [], "", [("NightmareNestTask.find_nest", True, "top=0.28")], [], True, ""))
    for lbl, chg in (("extra arg", daily.replace("def claim_daily(self):", "def claim_daily(self, extra):", 1)),
                     ("renamed", daily.replace("def claim_daily(self):", "def claim_daily_renamed(self):", 1))):
        br, bs = okww_src(chg), tmpdir()
        dr, first = [x for x in ov.drift(br) if not x["adapt"]], ov.drift_line(br, bs)
        check(f"overlay break {lbl}", (bool(dr), [texts.plain(x["why"]) for x in dr], texts.plain(first),
                                       "对不上" in first and "等我们适配" in first, ov.drift_line(br, bs) == first),
              (True, [[] for _ in dr], [], True, True))


# ------------------------------------------------------------ 4. gameupdate: Endfield, C2 precheck, boot & maintenance

def _part_gameupdate_endfield_and_boot():
    """Endfield launcher + C2 precheck/UIA, evidence cleanup, reruns, maintenance, stop, spmed & retry budget."""
    import app_main
    import boot_stages
    from ark_relay.core import plan as _plan, texts
    from ark_relay.core.desktop import Line, Screen
    from ark_relay.features import errwatch, evidence, gameupdate as gu, maintenance as _mt

    FakeDesk = _make_fake_desk(Line, Screen)
    spawned: list[str] = []
    gu._spawn = lambda e, cwd=None: spawned.append(Path(e).name) or True
    gu.kill = gu.kill = lambda *n: None
    nosleep = lambda s: None  # noqa: E731
    T = lambda d, hh, mm=0, ss=0: datetime(2026, 9, d, hh, mm, ss, tzinfo=gu.SERVER_TZ)  # noqa: E731
    ticking = lambda s, m: (lambda t=[s]: (t.append(t[-1] + timedelta(minutes=m)), t[-1])[1])  # noqa: E731

    # 1. Endfield launcher + C2 version precheck / UIA / OCR fallback + evidence cleanup
    d0 = FakeDesk([["登录", "开始游戏"]])
    d1 = FakeDesk([["登录", "更新游戏"], ["正在下载"], ["安装中"], ["开始游戏"],
                   ["资源初始化更新完成，请重启游戏", "确认"], ["正在编译着色器"], ["点击任意位置继续"]])
    p1, p2 = [], []
    check("Endfield launcher ready / full update / unreadable", (
        gu.update_endfield(d0, Path("Endfield.exe"), Path("Launcher.exe"), sleep=nosleep), d0.clicks,
        gu.update_endfield(d1, Path("Endfield.exe"), Path("Launcher.exe"), poll_s=0, problems=p1, sleep=nosleep),
        d1.clicks, "Endfield.exe" in spawned, p1,
        gu.update_endfield(FakeDesk([["登录", "公告"]]), Path("Endfield.exe"), Path("Launcher.exe"), problems=p2, sleep=nosleep),
        any("没读到按钮" in x for x in p2),
    ), ("", [], "终末地 客户端已通过启动器更新", ["更新游戏", "开始游戏", "确认", "开始游戏"], False, [], "", True))

    ef_dir = _write_files(tmpdir("c2-ef-"), {
        "games/Endfield Game/Endfield.exe": b"", "Launcher.exe": b"",
        "games/Endfield Game/config.ini": "[General]\ngame_version=1.7.2\n",
    })
    gexe, lexe = ef_dir / "games" / "Endfield Game" / "Endfield.exe", ef_dir / "Launcher.exe"
    k_c2, s_c2 = [], []
    with patched(gu, kill=lambda *n: k_c2.extend(n) or True, _spawn=lambda e, cwd=None: s_c2.append(e) or True):
        pr_s, pr_u = [], []
        o_same = gu.update_endfield(FakeDesk([], forbid=True), gexe, lexe, problems=pr_s, sleep=nosleep, fetch_latest=lambda: "1.7.2")
        ks_same, ss_same = list(k_c2), list(s_c2)
        d_uia = FakeDesk([
            Screen([Line("更新游戏", 800, 600, 120, 40)]),
            Screen([Line("系统提示", 929, 416, 80, 24), Line("所需空间：5 GB", 749, 475, 160, 24)]),
            Screen([Line("开始游戏", 800, 600, 120, 40)]),
            Screen([Line("点击任意位置继续", 500, 800, 200, 30)]),
        ], uia_ok=True)
        o_upd = gu.update_endfield(d_uia, gexe, lexe, problems=pr_u, sleep=nosleep, fetch_latest=lambda: "1.8.0")
    fb = FakeDesk([], uia_ok=False, ocr_fail=("确认",))
    how = gu._confirm_space(fb, Screen([Line("系统提示", 929, 416, 80, 24), Line("所需空间：2 GB", 749, 475, 160, 24)]))
    sd_ev = _write_files(tmpdir("c2-ev-"), {"evidence/2020-01-01/stale.txt": "old"})
    os.utime(sd_ev / "evidence" / "2020-01-01", (time.time() - 40 * 86400,) * 2)
    ev_c, ev_lg = [0], _WarnLog()
    with patched(evidence, check_sources=lambda: ev_c.__setitem__(0, ev_c[0] + 1) or ([], [])):
        boot_stages._stage_evidence_sources(types.SimpleNamespace(state_dir=sd_ev), None, ev_lg)
    check("C2 precheck, UIA->OCR->anchor fallback, fail-open & evidence cleanup", (
        gu.read_endfield_local_version(gexe, lexe),
        gu.fetch_endfield_latest_version(get=lambda _u: '{"version":"1.7.2","client_version":"1.7.2"}'),
        (o_same, ks_same, ss_same, pr_s), (o_upd, len(s_c2), pr_u, d_uia.uia_clicks, d_uia.ocr_clicks),
        (how, fb.uia_clicks, fb.ocr_clicks),
        gu.endfield_needs_update(gexe, lexe, fetch_latest=lambda: (_ for _ in ()).throw(OSError("timeout"))),
        (ev_c[0], (sd_ev / "evidence" / "2020-01-01").exists(), any("清掉 1 个超过 30 天的本地证据目录" in ln for ln in ev_lg.infos)),
    ), ("1.7.2", "1.7.2", ("", [], [], []),
        ("终末地 客户端已通过启动器更新", 1, [], [("Games", "更新游戏"), ("Games", "确认"), ("Games", "开始游戏")], []),
        ("按「系统提示」的位置", [("Games", "确认")], [("Games", "确认"), ("Games", "pt:1069,606")]),
        (None, "1.7.2", ""), (0, False, True)))

    # 1b. Hypergryph Launcher self-update precheck, modal click (UIA/OCR/anchor), boot_check & handle recovery (#263)
    _write_files(ef_dir, {"1.6.0/Games.exe": b"old"})
    # 仅有旧窗的开始按钮并不是已更新；在弹窗完成后模拟磁盘上的新版目录。
    def install_after_confirm(_seconds):
        if _seconds != 25:
            _write_files(ef_dir, {"1.7.3/Games.exe": b"new"})
    k_lu, s_lu = [], []
    with patched(gu, kill=lambda *n: k_lu.extend(n) or True, _spawn=lambda e, cwd=None: s_lu.append(e) or True):
        # Game version matches (1.7.2 == 1.7.2), but Launcher 1.6.0 -> 1.7.3 MUST trigger self-update (no Endfield.exe warmup!)
        pr_lu, pr_lu_both = [], []
        d_lu = FakeDesk([
            Screen([Line("系统提示", 929, 416, 64, 16), Line("检测到启动器版本更新，请您前往更新", 748, 485, 220, 16)]),
            Screen([], focus_missing=True),
            Screen([Line("开始游戏", 1380, 790, 90, 20)]),
        ], uia_ok=False, ocr_fail=("更新",))
        o_lu = gu.update_endfield(
            d_lu, gexe, lexe, poll_s=5, problems=pr_lu, sleep=install_after_confirm,
            fetch_latest=lambda: "1.7.2", fetch_launcher_latest=lambda: "1.7.3",
        )
        (ef_dir / "1.7.3" / "Games.exe").unlink()
        # Launcher self-update followed by a game update on the same run
        d_lu_both = FakeDesk([
            Screen([Line("系统提示", 929, 416, 64, 16), Line("检测到启动器版本更新，请您前往更新", 748, 485, 220, 16)]),
            Screen([Line("更新游戏", 1380, 790, 90, 20)]),
            Screen([Line("开始游戏", 1380, 790, 90, 20)]),
            Screen([Line("点击任意位置继续", 500, 800, 200, 30)]),
        ], uia_ok=True)
        o_lu_both = gu.update_endfield(
            d_lu_both, gexe, lexe, poll_s=5, problems=pr_lu_both, sleep=install_after_confirm,
            fetch_latest=lambda: "1.7.2", fetch_launcher_latest=lambda: "1.7.3",
        )
        (ef_dir / "1.7.3" / "Games.exe").unlink()
        # boot_check with budget>=180 self-updates launcher right at boot; budget<180 registers pending
        st_lu = tmpdir("lu-boot-")
        cfg_lu = types.SimpleNamespace(state_dir=st_lu, automas_dir=None, maaend_dir=ef_dir)
        d_boot_lu = FakeDesk([
            Screen([Line("系统提示", 929, 416, 64, 16), Line("检测到启动器版本更新，请您前往更新", 748, 485, 220, 16)]),
            Screen([Line("开始游戏", 1380, 790, 90, 20)]),
        ], uia_ok=True)
        with patched(gu, endfield_paths=lambda _m: (gexe, lexe), fetch_endfield_latest_version=lambda: "1.7.2"):
            n_blu, p_blu = gu.boot_check(
                cfg_lu, budget_s=600, now=T(14, 8, 47), maint_sources={}, hint=lambda _: "",
                launcher_check=lambda _: (True, "1.6.0", "1.7.3"), desk=d_boot_lu, sleep=install_after_confirm,
            )
            (ef_dir / "1.7.3" / "Games.exe").unlink()
            pend_after_ok = gu.pending(st_lu)
            n_blu_low, p_blu_low = gu.boot_check(
                cfg_lu, budget_s=60, now=T(14, 8, 59), maint_sources={}, hint=lambda _: "",
                launcher_check=lambda _: (True, "1.6.0", "1.7.3"), sleep=nosleep,
            )
            pend_after_low = gu.pending(st_lu)
    from ark_relay.core.config import RunRecord
    from ark_relay.features import handle as _h
    eng_lu = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=st_lu, maaend_dir=ef_dir))
    r_lf_outdated = RunRecord("2026-12-14/endfield/MaaEnd-06-32-38", "MaaEnd", "endfield", T(14, 10, 32), T(14, 10, 33), False, ["游戏启动失败"], {})
    r_lf_fresh = RunRecord("2026-12-14/endfield/MaaEnd-06-35-00", "MaaEnd", "endfield", T(14, 10, 35), T(14, 10, 36), False, ["游戏启动失败"], {})
    with patched(gu, endfield_paths=lambda _m: (gexe, lexe), in_maintenance=lambda *_a: ""), \
         patched(_h.efstatus, update_hint=lambda *_a, **_kw: ""):
        with patched(gu, endfield_launcher_needs_update=lambda _l: (True, "1.6.0", "1.7.3")):
            _h._confirm_unreachable(eng_lu, r_lf_outdated)
        with patched(gu, endfield_launcher_needs_update=lambda _l: (False, "1.7.3", "1.7.3")):
            _h._confirm_unreachable(eng_lu, r_lf_fresh)
    check("Hypergryph Launcher self-update precheck / modal / boot / handle (#263)", (
        gu.read_endfield_launcher_version(lexe),
        gu.fetch_endfield_launcher_latest(get=lambda _u: '{"action":1,"version":"1.7.3"}'),
        gu.endfield_needs_update(gexe, lexe, fetch_latest=lambda: "1.7.2", fetch_launcher_latest=lambda: "1.7.3"),
        (o_lu, pr_lu, ("Games", "pt:1069,606") in d_lu.ocr_clicks, "Endfield.exe" in k_lu),
        (o_lu_both, pr_lu_both, d_lu_both.uia_clicks),
        (len(n_blu), p_blu, pend_after_ok, "终末地" in pend_after_low, p_blu_low),
        (bool(r_lf_outdated.raw.get("maaend_unreachable")), "1.6.0" in str(r_lf_outdated.raw.get("maaend_unreachable_why")), bool(r_lf_fresh.raw.get("maaend_unreachable"))),
    ), ("1.6.0", "1.7.3", (True, "启动器 1.6.0", "启动器 1.7.3"),
        ("终末地 鹰角启动器已自更新", [], True, True),
        ("终末地 客户端已通过启动器更新", [], [("Games", "更新"), ("Games", "更新游戏"), ("Games", "开始游戏")]),
        (1, [], {}, True, []),
        (True, True, False)))

    # 1c. Hypergryph Launcher silent background self-update (#266: 1.7.3 -> 1.7.4 installs silently with no modal popup,
    # staying on 「开始游戏」 while creating 1.7.4/ on disk).
    ef_s = _write_files(tmpdir("lu-silent-"), {
        "games/Endfield Game/Endfield.exe": b"", "Launcher.exe": b"",
        "games/Endfield Game/config.ini": "[General]\ngame_version=1.7.2\n",
    })
    _write_files(ef_s, {"1.7.3/Games.exe": b"old"})
    gs_exe, ls_exe = ef_s / "games" / "Endfield Game" / "Endfield.exe", ef_s / "Launcher.exe"
    ks_sil, sleeps_sil = [], []
    def _spawn_sil(e, cwd=None):
        _write_files(ef_s, {"1.7.4/Games.exe": b"new"})
        return True
    with patched(gu, kill=lambda *n: ks_sil.extend(n) or True, _spawn=_spawn_sil):
        pr_sil = []
        d_sil = FakeDesk([Screen([Line("@开始游戏", 1324, 782, 115, 26)])])
        o_sil = gu.update_endfield(
            d_sil, gs_exe, ls_exe, poll_s=0, problems=pr_sil, sleep=lambda s: sleeps_sil.append(s),
            fetch_latest=lambda: "1.7.2", fetch_launcher_latest=lambda: "1.7.4",
        )
    # Delayed silent install: 1.7.5/ appears only on the second silent poll
    ks_del = []
    poll_n = [0]
    def _sleep_del(s):
        poll_n[0] += 1
        if poll_n[0] == 2:
            _write_files(ef_s, {"1.7.5/Games.exe": b"new"})
    with patched(gu, kill=lambda *n: ks_del.extend(n) or True, _spawn=lambda e, cwd=None: True):
        pr_del = []
        d_del = FakeDesk([Screen([Line("开始游戏", 1324, 782, 115, 26)]),
                          Screen([Line("开始游戏", 1324, 782, 115, 26)])])
        o_del = gu.update_endfield(
            d_del, gs_exe, ls_exe, poll_s=5, problems=pr_del, sleep=_sleep_del,
            fetch_latest=lambda: "1.7.2", fetch_launcher_latest=lambda: "1.7.5",
        )
    check("Hypergryph Launcher silent background self-update (#266)", (
        (o_sil, pr_sil, "Games.exe" in ks_sil),
        (o_del, pr_del, "Games.exe" in ks_del),
    ), (("终末地 鹰角启动器已自更新", [], True), ("终末地 鹰角启动器已自更新", [], True)))

    def failed_lookup():
        raise TimeoutError
    check("已知本机启动器、官方启动器查询超时，游戏同版也须回到界面",
          gu.endfield_needs_update(gs_exe, ls_exe, fetch_latest=lambda: "1.7.2", fetch_launcher_latest=failed_lookup),
          (None, "1.7.2", ""))
    (ef_s / "1.7.6").mkdir()
    modal = ["开始游戏0", "检测到启动器版本更新"]
    for first, lookup, want in ((["开始游戏0"], lambda: "1.7.6", "1.7.6"), (modal, lambda: "1.7.6", "1.7.6"),
                                (modal, failed_lookup, "新版")):
        stalled, faults, paused, kills = FakeDesk([first, ["开始游戏0"]], uia_ok=True), [], [], []
        with patched(gu, kill=lambda *n: kills.extend(n), _spawn=lambda e: True):
            got = gu.update_endfield(stalled, gs_exe, ls_exe, poll_s=5, budget_s=160, problems=faults, sleep=paused.append,
                                      fetch_launcher_latest=lookup, fetch_latest=lambda: "1.7.2")
        check(f"版本没落地时保留旧窗且明确报告，弹窗优先于背景按钮 {first}",
              (got, any(want in x for x in faults), "Games.exe" in kills, sum(paused) <= 160, len(stalled.uia_clicks)),
              ("", True, False, True, len(first) - 1))
    # 2. Pending CRUD, boot_check, run_deferred policy (Endfield, gameupdate_off, WuWa)
    st, cfg, _ = _endfield_cfg()
    now, dispatched = datetime(2026, 9, 2, 8, 46), []
    log_d = lambda s: dispatched.append(s) or (True, "ok")  # noqa: E731

    def deferred(rows, gname, why, screens=(("开始游戏",),)):
        _ledger(st, 2, *rows)
        gu.mark_pending(st, gname, why)
        dispatched.clear()
        return gu.run_deferred(cfg, now=now, desk=FakeDesk([list(s) for s in screens]), dispatch=log_d, sleep=nosleep)

    check("pending CRUD + boot_check hint", (
        gu.pending(st), gu.mark_pending(st, "终末地", "公告"), gu.mark_pending(st, "终末地", "又来"), gu.pending(st),
        (gu.clear_pending(st, "终末地"), gu.pending(st))[1],
        gu.boot_check(cfg, budget_s=600, now=now, maint_sources={}, hint=lambda n: "官方公告：今天 09:00 版本更新")[0],
        gu.pending(st),
        (gu.clear_pending(st, "终末地"), gu.boot_check(cfg, budget_s=600, now=now, maint_sources={}, hint=lambda n: ""), gu.pending(st))[2],
    ), ({}, True, False, {"终末地": "公告"}, {}, [], {"终末地": "官方公告：今天 09:00 版本更新"}, {}))

    n_ef, _, r_ef = deferred([{"script": "MaaEnd", "ok": False, "raw": {"maaend_unreachable": True}}], "终末地", "进不了游戏",
                             [["登录", "更新游戏"], ["正在下载"], ["开始游戏"], ["请重启游戏", "确认"], ["点击任意位置继续"]])
    r_ok = deferred([{"script": "MaaEnd", "ok": True, "raw": {}}], "终末地", "公告")
    r_ord = deferred([{"script": "MaaEnd", "ok": False, "failed_tasks": ["赠礼"], "raw": {}}], "终末地", "公告")[2]
    gu._store(st).set("updates", "gameupdate_off", True)
    gu.mark_pending(st, "终末地", "x")
    off_res = gu.run_deferred(cfg, now=now, desk=FakeDesk([], forbid=True), dispatch=log_d, sleep=nosleep)
    gu._store(st).set("updates", "gameupdate_off", False)
    gu.clear_pending(st, "终末地")
    spawned.clear()
    d_ww = FakeDesk([["公告", "立即更新"]])
    _ledger(st, 2, {"script": "OK-WW", "ok": False, "raw": {"okww_unreachable": True}})
    gu.mark_pending(st, "鸣潮", "维护")
    n_ww, p_ww, r_ww = gu.run_deferred(cfg, now=now, desk=d_ww, dispatch=log_d, sleep=nosleep)
    ww_sp, ww_cl, ww_pend = list(spawned), list(d_ww.clicks), gu.pending(st)
    ww_ord = deferred([{"script": "OK-WW", "ok": False, "raw": {}}], "鸣潮", "x")[2]
    check("deferred Endfield / off-switch / WuWa handover", (
        n_ef, r_ef, r_ok, r_ord, off_res, (ww_sp, ww_cl, n_ww, p_ww, r_ww, ww_pend, ww_ord),
        any(hasattr(mod, n) for mod in (gu, gu) for n in ("update_wuwa", "wuwa_launcher", "wuwa_update_day")),
    ), (["终末地 客户端已通过启动器更新（依据：进不了游戏）"], ["MaaEnd"], ([], [], []), [], ([], [], []),
        ([], [], [], [], ["OK-WW"], {}, []), False))

    # 3. Maintenance windows, daytime early-done & queue skips
    gu.save_windows(st, {"明日方舟": (T(4, 6), T(4, 12), "官方公告：09-04 06:00–12:00")})
    _ledger(st, 4, _row("MAA", False, {"maintenance": "官方公告", "fight_count": 0}, day=4, failed=["中止"]))
    gu.mark_pending(st, "明日方舟", "官方公告")
    sl_ak: list[float] = []
    _, p_ak, r_ak = gu.run_deferred(cfg, now=T(4, 13), desk=FakeDesk([["开始游戏"]]), dispatch=log_d,
                                    sleep=sl_ak.append, clock=ticking(T(4, 13), 10))
    gu.save_windows(st, {"终末地": (T(4, 6), T(4, 12), "官方公告")})
    _ledger(st, 4, {"script": "MaaEnd", "ok": False, "raw": {"maintenance": "官方公告"}})
    gu.mark_pending(st, "终末地", "官方公告")
    sl_ef, k_ef = [], []
    with patched(gu, kill=lambda *n: k_ef.append(n)):
        _, _, r_efm = gu.run_deferred(cfg, now=T(4, 10, 30), desk=FakeDesk([["开始游戏"]]), dispatch=log_d,
                                      sleep=sl_ef.append, clock=ticking(T(4, 10, 30), 1))
    st_d, cfg_d, _ = _endfield_cfg()
    _ledger(st_d, 4, _row("MAA", True, day=4))
    gu.save_windows(st_d, {"明日方舟": (T(4, 10), T(4, 16), "官方公告：09-04 10:00–16:00")})
    gu.mark_pending(st_d, "明日方舟", "官方公告")
    sl_d: list[float] = []
    _, p_d, r_d = gu.run_deferred(cfg_d, now=T(4, 9, 45), desk=FakeDesk([["x"]]), dispatch=log_d,
                                  sleep=sl_d.append, clock=ticking(T(4, 9, 45), 1))
    st_sk, cfg_sk, _ = _endfield_cfg()
    cfg_sk.automas_dir = st_sk
    two_q = lambda d: [{"name": "早班", "times": ["09:00"], "items": ["s1"]}, {"name": "晚班", "times": ["21:30"], "items": ["s1"]}]  # noqa: E731
    skipped, restored, k_sk = [], [], []
    skipper = lambda rec=True: (lambda q, sc: skipped.append((q, sc)) or (_skip_rec(sc, q) if rec else None))  # noqa: E731
    with patched(_plan, schedule=two_q), patched(gu, kill=lambda *n: k_sk.append(n)):
        gu.boot_check(cfg_sk, budget_s=600, now=T(4, 8, 46),
                      maint_sources={"明日方舟": lambda n: (T(4, 6), T(4, 12), "官方公告")}, hint=lambda n: "", skipper=skipper())
        sk_m = (list(skipped), "明日方舟" in gu.pending(st_sk), [r["script"] for r in gu.skips(st_sk)],
                gu.needs_rerun(st_sk, datetime(2026, 9, 4, 13, 0), "MAA"))
        dispatched.clear()
        _, p_sk, r_sk = gu.run_deferred(cfg_sk, now=T(4, 10, 30), desk=FakeDesk([["x"]]), dispatch=log_d,
                                        sleep=nosleep, clock=ticking(T(4, 10, 30), 1))
    done_sk = gu.restore_skips(st_sk, restorer=lambda rec: restored.append(rec["script"]) or True)
    check("maintenance windows, early-done & queue skips", (
        bool(gu.in_maintenance(st_d, "MAA", T(4, 10))), bool(gu.in_maintenance(st_d, "MAA", T(4, 16, 30))),
        gu.in_maintenance(st_d, "MAA", T(4, 19)), gu.in_maintenance(st_d, "MaaEnd", T(4, 10)),
        (r_ak, 600 in sl_ak, p_ak), (sl_ef.count(60) >= 1, 120 in sl_ef, r_efm, k_ef),
        (sl_d, r_d, p_d, "明日方舟" in gu.pending(st_d), gu.relay_updates_client("终末地"), gu.relay_updates_client("明日方舟")),
        sk_m, (r_sk, dispatched, p_sk, k_sk, done_sk, restored, gu.skips(st_sk)),
    ), (True, True, "", "", (["MAA"], False, []), (True, True, ["MaaEnd"], [("Endfield.exe",), ("Games.exe",), ("Endfield.exe",)]),
        ([], [], [], False, True, False), ([("早班", "MAA")], True, ["MAA"], True),
        (["MAA"], ["MAA"], [], [], ["MAA→「早班」"], ["MAA"], [])))

    # 4. Manual stop (停一切), torn ledger, boot_check announcement errors & cached windows
    keep = _capture(gu.log, _LogGrab(logging.INFO), logging.INFO)
    msgs = lambda: [r.getMessage() for r in keep.records]  # noqa: E731
    l930 = [
        _row("MAA", True, hms="05:01:02"),
        _row("OK-WW", False, {"okww_error": "进不了游戏"}, hms="09:19:00"),
        _row("OK-WW", False, {"okww_error": "进不了游戏"}, hms="09:30:00"),
        _row("OK-WW", True, {"manual_stop": "09:46 停一切"}, hms="09:40:56"),
        _row("MaaEnd", False, {"manual_stop": "09:46 停一切"}, hms="09:46:45"),
    ]
    n930 = T(30, 8, 49, 50)
    _ledger(st, 30, *l930)
    c_ms = (gu.last_run_ok(st, n930, "OK-WW"), gu.last_run_ok(st, n930, "MaaEnd"), gu.last_run_ok(st, n930, "MAA"),
            gu.needs_rerun(st, n930, "OK-WW"), gu.needs_rerun(st, n930, "MaaEnd"),
            gu.stopped_today(st, n930, "OK-WW"), gu.stopped_today(st, n930, "MAA"))
    blk = []
    for raw in ({"okww_unreachable": True}, {"maintenance": "维护"}):
        _ledger(st, 30, *(l930[:3] + [dict(l930[2], raw=raw)] + l930[3:]))
        blk.append(gu.needs_rerun(st, n930, "OK-WW"))
    with (st / "ledger-2026-09-30.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"script": "MAA", "ok": tr\n[1, 2]\n')
    torn = (gu.stopped_today(st, n930, "OK-WW"), gu.last_run_ok(st, n930, "OK-WW"))
    _ledger(st, 30, *([r for r in l930 if r["script"] != "MaaEnd"][:3] + [_row("OK-WW", False, {"okww_unreachable": True}, hms="09:35:00")]))
    un_ok = gu.needs_rerun(st, n930, "OK-WW")
    _ledger(st, 30, *l930)
    _c, _r, _p, _n = [], [], [], []
    gu._rerun_script(types.SimpleNamespace(state_dir=st), n930, lambda s: _c.append(s) or (True, "ok"), "OK-WW", _r, _p, _n)
    check("manual_stop, torn ledger & _rerun_script", (c_ms, blk, torn, un_ok, (_c, _r, _p, _n)),
          ((False, None, True, False, False, "09:46 停一切", ""), [False, False], ("09:46 停一切", False), True,
           ([], [], [], ["OK-WW：今天 09:46 停一切停过，已停，未补"])))

    cfg.automas_dir = st
    src_ww = {"鸣潮": lambda n: (T(30, 4), T(30, 11), "官方公告：「甲」3.7（09-30 04:00–11:00）")}
    w_ww, w_old = (T(30, 4), T(30, 11), "官方公告：鸣潮 3.7"), (T(28, 4), T(28, 11), "官方公告：前天")
    with patched(_plan, schedule=two_q):
        skipped.clear()
        keep.records.clear()
        gu.boot_check(cfg, budget_s=600, now=n930, maint_sources=src_ww, hint=lambda n: "", skipper=skipper())
        c_reg = ("鸣潮" in gu.pending(st), list(skipped), any("终末地公告——今天没有版本更新" in m for m in msgs()))
        gu.clear_pending(st, "鸣潮")
        _ledger(st, 30, *(l930[:3] + [dict(l930[3], raw={"general_result": "Success!"})] + l930[4:]))
        skipped.clear()
        keep.records.clear()
        gu.boot_check(cfg, budget_s=600, now=n930, maint_sources=src_ww, hint=lambda n: "", skipper=skipper(False))
        c_done = ("鸣潮" in gu.pending(st), list(skipped), any("OK-WW 今天已成功过，不登记" in m for m in msgs()))
        keep.records.clear()
        _, pr_h = gu.boot_check(cfg, budget_s=600, now=n930, maint_sources={},
                                hint=lambda n: (_ for _ in ()).throw(OSError("down")))
        c_herr = (pr_h, sum(1 for r in keep.records if r.levelno == logging.WARNING and "终末地公告读不到" in r.getMessage()),
                  [m for m in msgs() if "今天没有版本更新" in m or "当作今天" in m])
        gu.save_windows(st, {"鸣潮": w_ww, "终末地": w_old})
        keep.records.clear()
        gu.boot_check(cfg, budget_s=600, now=n930, hint=lambda n: "",
                      maint_sources={"鸣潮": lambda n: (_ for _ in ()).throw(OSError("err")), "明日方舟": lambda n: None})
        c_part = (gu.windows(st).get("鸣潮") == w_ww, "终末地" in gu.windows(st),
                  any("沿用已存窗口" in m for m in msgs()), any("今天没有游戏停服维护" in m for m in msgs()))
        keep.records.clear()
        with patched(_mt, today=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))):
            gu.boot_check(cfg, budget_s=600, now=n930, maint_sources={}, hint=lambda n: "")
        c_tot = (gu.windows(st).get("鸣潮") == w_ww, any("维护公告读不到（全部）" in m for m in msgs()))
        gu.boot_check(cfg, budget_s=600, now=n930, maint_sources={"鸣潮": lambda n: None}, hint=lambda n: "")
    check("boot_check maint registration, errors & cached windows",
          (c_reg, c_done, c_herr, c_part, c_tot, gu.windows(st)),
          ((True, [("早班", "OK-WW")], True), (False, [], True),
           (["终末地：官方公告读不到，今天有没有版本更新不知道"], 1, []), (True, False, True, False), (True, True), {}))

    # 5. boot_id, Screen fuzzy, default bulletin, MAA unreachable, spmed_check & _prepare_until_ready
    gu.mark_run(st, datetime.now(), boot_id="b1")
    a_dir = _write_files(tmpdir(), {"maaend/interface.json": json.dumps({"version": "v2.28.0-beta.4"})})
    acfg = types.SimpleNamespace(state_dir=a_dir, maa_dir=a_dir / "maa", maaend_dir=a_dir / "maaend", okww_dir=None, automas_dir=a_dir)
    no_net = lambda *a, **k: (_ for _ in ()).throw(OSError("unreachable"))  # noqa: E731
    with patched(urllib.request, urlopen=no_net):
        _, pr_bn = gu.boot_check(acfg, budget_s=600, now=n930, maint_sources={})
    _ledger(a_dir, 30, _row("MAA", False, {"maa_unreachable": True}, hms="05:01:02", failed=["MAA 未能正确登录 PRTS"]))
    r_unr = gu.needs_rerun(a_dir, n930, "MAA")
    _ledger(a_dir, 30, _row("MAA", False, {"maa_error": "关卡失败"}, hms="05:01:02", failed=["MAA 未能正确登录 PRTS"]))
    sp_res = []
    for node in ({"next": ["X"], "action": "Click"},
                 {"action": "Click", "recognition": {"type": "And", "param": {"all_of": ["Y", {"param": {}, "type": "OCR"}]}}},
                 {"action": "Click", "recognition": {"type": "And", "param": {"all_of": ["YellowConfirmButtonType2"]}}}):
        _write_files(a_dir, {
            "maaend/resource/pipeline/nodes.json": json.dumps({"AutoUseSpMedicationQuickUse": node}),
            "data/u1/Default/ConfigFile/mxu-MaaEnd.json": json.dumps({"instances": [{"tasks": [{"taskName": "AutoUseSpMedication", "enabled": True}]}]}),
        })
        sp_res.append((gu.spmed_check(acfg), gu.spmed_check(acfg),
                       json.loads((a_dir / "data/u1/Default/ConfigFile/mxu-MaaEnd.json").read_text(encoding="utf-8"))["instances"][0]["tasks"][0]["enabled"]))

    t0 = datetime(2026, 10, 6, 9, 0)
    def run_prep(rounds, mins=60):
        it, t, rp, pp = iter(rounds), [t0], _LogGrab(), []
        gu.log.addHandler(rp)
        try:
            with patched(gu, _prepare_client=lambda c, d_, g, p, sl, **k: (
                    t.__setitem__(0, t[0] + timedelta(minutes=10)), next(it, lambda _p: (False, ""))(p))[1]):
                rd, _ = gu._prepare_until_ready(None, None, "终末地", deadline=t0 + timedelta(minutes=mins),
                                                clock=lambda: t[0], sleep=nosleep, problems=pp)
        finally:
            gu.log.removeHandler(rp)
        ws = [r for r in rp.records if r.levelno == logging.WARNING]
        return rd, pp, [r.getMessage() for r in ws], [texts.plain(errwatch.first_line(r)) for r in ws]

    ce, se, oe = "终末地：点「更新游戏」没点上", "终末地：启动器画面没读到按钮（截图 x）：…", "终末地：更新后游戏仍说客户端已过时"
    r_o, pr_o, _, _ = run_prep([lambda p: (p.append(oe), (False, ""))[1], lambda p: (True, ""), lambda p: (True, "")], 25)
    r_h, pr_h, ws_h, pl_h = run_prep([lambda p: (p.append(ce), (False, ""))[1], lambda p: (True, "终末地 客户端已通过启动器更新")])
    r_u = run_prep([lambda p: (p.append(oe), (False, ""))[1], lambda p: (True, "终末地 客户端已通过启动器更新")])[:3]
    r_dl, pr_dl, ws_dl, _ = run_prep([lambda p: (p.append(ce), (False, ""))[1], lambda p: (p.append(se), (False, ""))[1]], 25)
    budgets, rb, tf6, pr_f6 = [], [], [T(4, 13)], []
    with patched(gu, endfield_paths=lambda d_: (Path("Endfield.exe"), Path("Launcher.exe")),
                 update_endfield=lambda d_, g, l, budget_s=2400, problems=None, sleep=None: budgets.append(budget_s) or ""):
        for mins in (25, 180):
            gu._prepare_until_ready(cfg, FakeDesk([["x"]]), "终末地", deadline=T(4, 13) + timedelta(minutes=mins),
                                    clock=lambda: T(4, 13), sleep=nosleep, problems=[])
    def _rf6(c, d_, g, p, sl, budget_s=2400.0):
        rb.append(budget_s)
        tf6[0] += timedelta(minutes=10)
        p.append(f"终末地：{budget_s / 60:.0f} 分钟内没等到下载完")
        return False, ""
    with patched(gu, _prepare_client=_rf6):
        gu._prepare_until_ready(None, None, "终末地", deadline=T(4, 13) + timedelta(minutes=15),
                                clock=lambda: tf6[0], sleep=nosleep, problems=pr_f6)
    check("boot_id, Screen fuzzy, bulletin, MAA unreachable, spmed & _prepare_until_ready", (
        gu.should_run(st, datetime.now(), boot_id="b1"), gu.should_run(st, datetime.now(), boot_id="b2"),
        Screen([Line("更 新 游 戏", 10, 10, 50, 20)]).find("更新游戏").center,
        Screen([Line("@丹始游戏", 1324, 782, 200, 40)]).find("开始游戏") is not None,
        Screen([Line("@丹始游戏", 1324, 782, 200, 40)]).find("更新游戏") is None,
        Screen([Line("确人", 0, 0, 10, 10)]).find("确认") is None,
        [x for x in pr_bn if x.startswith("终末地")], _mt.update_hint(fetch=no_net), r_unr, gu.needs_rerun(a_dir, n930, "MAA"),
        sp_res, (r_o, any("客户端已过时" in x and "没准备好" in x for x in pr_o)),
        (r_h, pr_h, [ce in w for w in ws_h], pl_h), r_u,
        (r_dl, any(ce in x for x in pr_dl), any(se in x for x in pr_dl), ws_dl), budgets, rb, pr_f6,
    ), (False, True, (35, 20), True, True, True, ["终末地：官方公告读不到，今天有没有版本更新不知道"], "", True, False,
        [("unknown", "unknown", True), ("broken", "broken", True), ("", "", True)], (False, True),
        (True, [], [True], [[]]), (True, [], []), (False, True, True, []), [1500.0, 2400.0], [900.0], ["终末地：15 分钟内没等到下载完"]))

    # 6. heal_essence_scaling_race (#265): exact buggy shape patched atomically, idempotent, safe on upstream fix / DirectHit target / unreadable
    es_root = tmpdir("es-race-")
    es_nodes = es_root / "resource" / "pipeline" / "nodes.json"
    buggy_doc = {
        "AutoEssenceChooseScalingPre": {"next": ["AutoEssenceChooseScaling1", "AutoEssenceAfterChooseScaling"], "pre_wait_freezes": 1000},
        "AutoEssenceChooseScaling1": {"recognition": {"type": "TemplateMatch", "param": {"template": "x1.png"}}, "action": {"type": "Click"}},
        "AutoEssenceAfterChooseScaling": {"next": ["[JumpBack]AutoEssenceChooseOverrideOff", "[JumpBack]AutoEssenceChooseOverrideOn", "AutoEssenceConfirmObtain"]},
        "AutoEssenceChooseOverrideOff": {"recognition": {"type": "And", "param": {"all_of": ["A"]}}, "action": {"type": "Click"}},
        "AutoEssenceChooseOverrideOn": {"recognition": {"type": "And", "param": {"all_of": ["B"]}}, "action": {"type": "Click"}},
        "AutoEssenceConfirmObtain": {"recognition": {"type": "TemplateMatch", "param": {"template": "ok.png"}}, "action": {"type": "Click"}},
        "OtherNode": {"desc": "untouched"},
    }
    _write_files(es_root, {"resource/pipeline/nodes.json": json.dumps(buggy_doc, ensure_ascii=False, indent=4)})
    h1_ok, h1_note = gu.heal_essence_scaling_race(es_root)
    after_doc = json.loads(es_nodes.read_text(encoding="utf-8"))
    mt_after = es_nodes.stat().st_mtime_ns
    h2_ok, h2_note = gu.heal_essence_scaling_race(es_root)
    mt_second = es_nodes.stat().st_mtime_ns
    # 上游若给 AutoEssenceAfterChooseScaling 补了 recognition 或目标节点缺少 recognition，一律不动
    up_fixed = copy.deepcopy(buggy_doc)
    up_fixed["AutoEssenceAfterChooseScaling"]["recognition"] = {"type": "OCR", "param": {"expected": ["确认"]}}
    es_nodes.write_text(json.dumps(up_fixed), encoding="utf-8")
    h_up = gu.heal_essence_scaling_race(es_root)[0]
    bad_tgt = copy.deepcopy(buggy_doc)
    bad_tgt["AutoEssenceChooseOverrideOff"].pop("recognition")
    es_nodes.write_text(json.dumps(bad_tgt), encoding="utf-8")
    h_bad = gu.heal_essence_scaling_race(es_root)[0]
    es_nodes.write_text("{broken json", encoding="utf-8")
    h_corrupt = gu.heal_essence_scaling_race(es_root)[0]
    check("heal_essence_scaling_race patch/idempotent/guards", (
        h1_ok, bool(h1_note), texts.plain(h1_note),
        after_doc["AutoEssenceChooseScalingPre"]["next"],
        after_doc["AutoEssenceChooseScalingPre"]["pre_wait_freezes"],
        after_doc["OtherNode"],
        h2_ok, h2_note, mt_after == mt_second,
        h_up, h_bad, h_corrupt, gu.heal_essence_scaling_race(None)[0],
    ), (
        True, True, [],
        ["AutoEssenceChooseScaling1", "[JumpBack]AutoEssenceChooseOverrideOff", "[JumpBack]AutoEssenceChooseOverrideOn", "AutoEssenceConfirmObtain"],
        1000, {"desc": "untouched"},
        False, "", True,
        False, False, False, False,
    ))

    # 7. #281: SceneNoticeRewardsConfirm*ClickSuccess inverse+Or -> inverse+And self-heal, idempotent, guarded
    rw_root = tmpdir("rw-close-")
    rw_nodes = rw_root / "resource" / "pipeline" / "nodes.json"
    rw_doc = {
        "SceneNoticeRewardsConfirmClick": {"action": {"type": "Click"}, "recognition": {"type": "And", "param": {"all_of": ["InNoticeRewards", "CloseRewardsButton"], "box_index": 1}}},
        "SceneNoticeRewardsConfirmClickSuccess": {"inverse": True, "recognition": {"type": "Or", "param": {"any_of": ["InNoticeRewards", "CloseRewardsButton"]}}},
        "SceneNoticeRewardsConfirmWithAnchorClick": {"action": {"type": "Click"}, "recognition": {"type": "And", "param": {"all_of": ["InNoticeRewards", "CloseRewardsButton"], "box_index": 1}}},
        "SceneNoticeRewardsConfirmWithAnchorClickSuccess": {"inverse": True, "recognition": {"type": "Or", "param": {"any_of": ["InNoticeRewards", "CloseRewardsButton"]}}},
    }
    _write_files(rw_root, {"resource/pipeline/nodes.json": json.dumps(rw_doc, ensure_ascii=False, indent=4)})
    r1_ok, r1_note = gu.heal_essence_scaling_race(rw_root)
    rw_after = json.loads(rw_nodes.read_text(encoding="utf-8"))
    rw_mt1 = rw_nodes.stat().st_mtime_ns
    r2_ok, r2_note = gu.heal_essence_scaling_race(rw_root)
    rw_mt2 = rw_nodes.stat().st_mtime_ns
    # 上游改了入口条件或加了额外参数时零改动
    rw_guard = copy.deepcopy(rw_doc)
    rw_guard["SceneNoticeRewardsConfirmClick"]["recognition"]["type"] = "Or"
    rw_guard["SceneNoticeRewardsConfirmWithAnchorClickSuccess"]["recognition"]["param"]["extra"] = 1
    rw_nodes.write_text(json.dumps(rw_guard), encoding="utf-8")
    r_guard = gu.heal_essence_scaling_race(rw_root)[0]
    check("#281 rewards close inverse+Or -> inverse+And", (
        r1_ok, bool(r1_note), texts.plain(r1_note),
        rw_after["SceneNoticeRewardsConfirmClickSuccess"]["recognition"],
        rw_after["SceneNoticeRewardsConfirmWithAnchorClickSuccess"]["recognition"],
        rw_after["SceneNoticeRewardsConfirmWithAnchorClickSuccess"]["inverse"],
        r2_ok, r2_note, rw_mt1 == rw_mt2, r_guard,
    ), (
        True, True, [],
        {"type": "And", "param": {"all_of": ["InNoticeRewards", "CloseRewardsButton"]}},
        {"type": "And", "param": {"all_of": ["InNoticeRewards", "CloseRewardsButton"]}},
        True,
        False, "", True, False,
    ))


# ------------------------------------------------------------ 5. gameupdate: open wait, midnight & skip restoration

def _part_gameupdate_wait_and_restore():
    """Open wait skip/stop/abandon, midnight-crossing maintenance windows & queue-skip restoration on every path."""
    from ark_relay.core.desktop import Line, Screen
    from ark_relay.features import errwatch, gameupdate as gu

    FakeDesk = _make_fake_desk(Line, Screen)
    st, cfg, _ = _endfield_cfg()
    gu._spawn = lambda e, cwd=None: True
    gu.kill = gu.kill = lambda *n: None
    restored, real_restore = [], gu.restore_skips
    gu.restore_skips = lambda sd, restorer=None, **kw: real_restore(
        sd, restorer=lambda r: restored.append((r["script"], r.get("day"))) or True, **kw
    )
    T = lambda d, hh, mm=0: datetime(2026, 9, d, hh, mm, tzinfo=gu.SERVER_TZ)  # noqa: E731
    win, now = (T(4, 6), T(4, 16), "官方公告：09-04 06:00–16:00"), T(4, 10, 30)
    slept, disp, t_cur = [], [], [now]
    clk = lambda: (t_cur.__setitem__(0, t_cur[0] + timedelta(minutes=1)), t_cur[0])[1]  # noqa: E731

    def setup_p(*rows, window=win, gname="终末地"):
        _ledger(st, 4, *rows)
        gu.save_windows(st, {gname: window})
        gu.mark_pending(st, gname, "官方公告")
        slept.clear()
        disp.clear()
        restored.clear()
        t_cur[0] = now

    def deferred(desk, *, at=now, sleep=slept.append, clock=clk, **kw):
        return gu.run_deferred(cfg, now=at, desk=desk, dispatch=lambda s: disp.append(s) or (True, "ok"),
                               sleep=sleep, clock=clock, **kw)

    setup_p({"script": "MaaEnd", "ok": True, "raw": {}})
    n1, p1, r1 = deferred(FakeDesk([["更新游戏"], ["正在下载"], ["开始游戏"], ["点击任意位置继续"]]), stopping=lambda: False)
    check("ready & already OK skips 5.5h open wait",
          (any("已通过启动器更新" in n for n in n1), 60 in slept, 120 in slept, disp, r1, p1, gu.pending(st)),
          (True, False, False, [], [], [], {}))

    setup_p({"script": "MaaEnd", "ok": False, "raw": {"maintenance": "官方公告", "manual_stop": "09:46 停一切"}})
    n2, _, r2 = deferred(FakeDesk([["开始游戏"]]), stopping=lambda: False)
    check("ready & stopped skips open wait, writes 已停，未补",
          (60 in slept, 120 in slept, any("已停，未补" in n for n in n2), disp, r2, gu.pending(st)),
          (False, False, True, [], [], {}))

    setup_p({"script": "MaaEnd", "ok": False, "raw": {"maintenance": "官方公告"}})
    gu._add_skip(st, _skip_rec("MaaEnd", day="2026-09-04"))
    cnt = [0]
    _, p3, r3 = deferred(FakeDesk([["开始游戏"]]),
                         sleep=lambda s: (slept.append(s), cnt.__setitem__(0, cnt[0] + (s == 60))),
                         stopping=lambda: cnt[0] >= 2)
    check("stopping() exits open wait, keeps pending, restores skips",
          (slept.count(60), 120 in slept, disp, r3, p3, "终末地" in gu.pending(st), [r[0] for r in restored]),
          (2, False, [], [], [], True, ["MaaEnd"]))

    # Maintenance skip survives hot-deploy restore_skips (stopping() -> rerun_verdict stays True),
    # and evening boot after morning maintenance detects missed morning slot when OK-WW never ran today.
    st_rs, cfg_rs, _ = _endfield_cfg()
    cfg_rs.automas_dir = st_rs
    gu.save_windows(st_rs, {"鸣潮": (T(22, 4), T(22, 11), "官方公告：4.0维护")})
    gu.mark_pending(st_rs, "鸣潮", "官方公告：4.0维护")
    gu._add_skip(st_rs, _skip_rec("OK-WW", "早班", day="2026-09-22"))
    gu.restore_skips(st_rs, restorer=lambda rec: True, manual_too=False)
    after_restore = (gu.skips(st_rs), gu.needs_rerun(st_rs, T(22, 10, 45), "OK-WW"))
    # Manual "queue" skip still suppresses rerun even if update_skipped was recorded
    gu._add_skip(st_rs, {**_skip_rec("OK-WW", "早班", day="2026-09-22"), "source": "queue", "sources": ["queue"]})
    manual_blocks = gu.needs_rerun(st_rs, T(22, 10, 45), "OK-WW")
    gu.clear_pending(st_rs, "鸣潮")
    after_clear = gu.needs_rerun(st_rs, T(22, 10, 45), "OK-WW")
    # Evening boot (21:20) after 04:00-11:00 maintenance when OK-WW never ran today
    st_ev, cfg_ev, _ = _endfield_cfg()
    cfg_ev.automas_dir = st_ev
    ev_sched = lambda d: [  # noqa: E731
        {"name": "早班", "times": ["09:00"], "kinds": ["MAA", "OK-WW", "MaaEnd"], "items": ["s1"]},
        {"name": "晚班", "times": ["21:30"], "kinds": ["MAA"], "items": ["s1"]},
    ]
    from ark_relay.core import plan as _plan
    with patched(_plan, schedule=ev_sched):
        gu.boot_check(cfg_ev, budget_s=600, now=T(22, 21, 20),
                      maint_sources={"鸣潮": lambda n: (T(22, 4), T(22, 11), "4.0维护")}, hint=lambda n: "")
        ev_needs = ("鸣潮" in gu.pending(st_ev), gu.needs_rerun(st_ev, T(22, 21, 45), "OK-WW"))
        # Already ran & succeeded today -> evening boot does NOT re-run
        _ledger(st_ev, 22, _row("OK-WW", True, day=22, hms="11:20:00"))
        ev_done = gu.needs_rerun(st_ev, T(22, 21, 45), "OK-WW")
    check("maintenance skip survives hot-deploy restore & evening boot catches unrun morning slot",
          (after_restore, manual_blocks, after_clear, ev_needs, ev_done),
          (([], True), False, False, (True, True), False))

    gu.save_windows(st, {"终末地": win})
    gu.mark_pending(st, "终末地", "官方公告")
    slept.clear()
    disp.clear()
    t_cur[0] = now
    errwatch.clear_stopping()
    try:
        deferred(FakeDesk([["开始游戏"]]), sleep=lambda s: (slept.append(s), errwatch.mark_stopping() if s == 60 else None))
        check("default stopping tracks errwatch.going_down()", (slept.count(60), 120 in slept, disp), (1, False, []))
    finally:
        errwatch.clear_stopping()

    setup_p({"script": "MaaEnd", "ok": False, "raw": {"maintenance": "官方公告"}}, window=(T(4, 6), T(4, 12), "官方公告"))
    tl = [T(4, 13, 55)]
    _, p4, r4 = deferred(FakeDesk([["登录", "公告"]]), at=T(4, 13, 55),
                         clock=lambda: (tl.__setitem__(0, tl[0] + timedelta(minutes=1)), tl[0])[1], stopping=lambda: False)
    check("abandon past deadline clears pending & restart is silent", (
        any("仍没准备好客户端，今天不补跑" in p for p in p4), disp, r4, gu.pending(st),
        deferred(FakeDesk([], forbid=True), at=T(4, 14, 5), clock=lambda: T(4, 14, 5), stopping=lambda: False),
    ), (True, [], [], {}, ([], [], [])))

    # Midnight-crossing maintenance window
    day1_n, day2_s, day2_e = T(4, 23, 40), T(5, 0, 5), T(5, 2)
    win_m = (T(4, 23), day2_e, "官方公告：09-04 23:00–09-05 02:00")
    (st / "ledger-2026-09-05.jsonl").unlink(missing_ok=True)
    _ledger(st, 4, *({"script": s, "ok": False, "raw": {"maintenance": "官方公告"}} for s in ("MaaEnd", "OK-WW")))
    for gn, sn in (("终末地", "MaaEnd"), ("鸣潮", "OK-WW")):
        gu.save_windows(st, {gn: win_m})
        gu.mark_pending(st, gn, "官方公告")
        tm, slm, dam, klm = [day2_s], [], [], []
        with patched(gu, kill=lambda *n, _k=klm: _k.extend(n)):
            _, pm, rm = gu.run_deferred(
                cfg, now=day1_n, desk=FakeDesk([["开始游戏"]]),
                dispatch=lambda s, _t=tm, _d=dam: _d.append((s, _t[0])) or (True, "ok"),
                sleep=lambda s, _t=tm, _sl=slm: (_sl.append(s), _t.__setitem__(0, _t[0] + timedelta(seconds=s))),
                clock=lambda _t=tm: _t[0], stopping=lambda: False,
            )
        check(f"midnight-crossing {gn}", (
            slm.count(60) >= 115, 120 in slm, rm, pm,
            len(dam) == 1 and dam[0][0] == sn and dam[0][1] >= day2_e + timedelta(seconds=120),
            ("Endfield.exe" in klm) if gn == "终末地" else True, gu.pending(st),
        ), (True, True, [sn], [], True, True, {}))

    # Skip restoration on exception, empty pending & boot_check
    mk_c = lambda: types.SimpleNamespace(state_dir=tmpdir(), automas_dir=None, maa_dir=None, maaend_dir=None, okww_dir=None)  # noqa: E731
    c1, c2, c3 = mk_c(), mk_c(), mk_c()
    gu._add_skip(c1.state_dir, _skip_rec(day="2026-09-04"))
    gu.mark_pending(c1.state_dir, "明日方舟", "维护")
    restored.clear()
    with patched(gu, _prepare_until_ready=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))):
        exc_m = _raised(gu.run_deferred, c1, now=T(4, 10, 30), desk=object(), dispatch=lambda s: (True, "ok"), sleep=lambda s: None)
    r_exc = (exc_m.startswith("RuntimeError"), list(restored), gu.skips(c1.state_dir))
    gu._add_skip(c2.state_dir, _skip_rec(day="2026-09-04"))
    restored.clear()
    gu.run_deferred(c2, now=T(4, 10, 30), desk=object())
    r_emp = (list(restored), gu.skips(c2.state_dir))
    restored.clear()
    for ex in ({"day": "2026-09-04"}, {"queueId": "Q2", "queue": "晚班", "day": "2026-09-05"}, {"queueId": "Q3", "queue": "午班"}):
        gu._add_skip(c3.state_dir, _skip_rec(**ex))
    gu.boot_check(c3, budget_s=0, now=T(5, 8, 40), hint=lambda n: "", maint_sources={})
    check("skip restoration on exception / empty / boot_check",
          (r_exc, r_emp, sorted(restored, key=str), [r["queue"] for r in gu.skips(c3.state_dir)]),
          ((True, [("MAA", "2026-09-04")], []), ([("MAA", "2026-09-04")], []),
           sorted([("MAA", "2026-09-04"), ("MAA", None)], key=str), ["晚班"]))


# ------------------------------------------------------------ 6. efstart, MaaEnd windowed launch & collect_retry

def _part_efstart_and_windowed_launch():
    """Endfield launcher helper, watchdog grace, maaend_launch, efstart.install, start_via_maaend & collect_retry."""
    import app_main
    import boot_stages
    from ark_relay.core import texts
    from ark_relay.features import collect_retry as cr, commands, efstart as ef, maaend_launch as ml, maaend_watchdog, selfcheck

    FX = fx_dir(HERE, "fixtures") / "maaend-v2.33.0-launch"
    BETA2 = fx_dir(HERE, "gamesim") / "upstream" / "maaend-v2.33.0-beta.2"
    MACHINE_ARGS = (
        '{"LaunchGamePCRegion":"CN","LaunchGamePCLauncherPath":"Auto","LaunchGamePCGameSetting":"Yes",'
        '"LaunchGamePCLanguage":"Unchanged","LaunchGamePCDisplayType":"Window","LaunchGamePCResolution":"1280x720",'
        '"LaunchGamePCGraphicsQuality":"Unchanged","LaunchGamePCFrameRate":"Unchanged","LaunchGamePCAutoHDR":"Unchanged"}'
    )
    RESTORE = {"CloseGamePC": {"attach": {
        "ApplyGameSetting": True, "GameSettingRegion": "CN", "GameSettingLanguage": "Unchanged",
        "GameSettingDisplayType": "Fullscreen", "ResolutionWidth": 1920, "ResolutionHeight": 1080,
    }}}

    class _Desk:
        def __init__(self, *, game=False, code=0):
            self.game, self.code, self.events = game, code, []

        def probes(self):
            def _run(argv, cwd, timeout):
                self.events.append(("run", argv, cwd, timeout))
                if self.code == 0:
                    self.game = True
                return self.code, "failed" if self.code else ""
            return ef.Probes(
                running=lambda n: {x for x in n if x == "Endfield.exe" and self.game},
                kill=lambda *n: (self.events.append(("kill",) + n),
                                 setattr(self, "game", self.game and "Endfield.exe" not in n), True)[2],
                run=_run, wake=lambda: self.events.append(("wake",)) or True, sleep=lambda s: None,
            )

    # 1. run_once, helper_alive + Watchdog, run_on_desktop + STOPPED & _single mutex
    home, md = tmpdir() / "efstart", _maaend_copy(FX)
    home.mkdir()
    lock = lambda got: (lambda w: contextlib.nullcontext(got))  # noqa: E731
    sd = _write_files(tmpdir(), {"efstart/running.json": json.dumps({"pid": 4242}),
                                 "efstart/efstart.py": "# t\n", "debug/go-service.stderr.log": ""})
    snap = {"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "运行"}}}}}}]}
    clk, killed = [1000.0], []
    dog = maaend_watchdog.Watchdog(
        types.SimpleNamespace(send=lambda *a, **k: []), sd / "debug", clock=lambda: clk[0], snapshot=lambda: snap,
        processes=lambda: [("MaaEnd.exe", 100), ("pythonw.exe", 4242)],
        kill=lambda pid, img: killed.append(pid) or (True, ""), plugin_paths=lambda: {}, active=True, state_dir=sd,
    )
    for _ in range(20):
        clk[0] += 60
        dog.tick(0, 0, "")
    k_alive = list(killed)
    (sd / "efstart" / ef.RUNNING).unlink()
    for _ in range(20):
        clk[0] += 60
        dog.tick(0, 0, "")
    (sd / "efstart" / ef.RUNNING).write_text(json.dumps({"pid": 4242}), encoding="utf-8")
    sp_c, polls = [], []
    def fake_sp(exe, cwd, args):
        sp_c.append((Path(exe).name, args))
        Path(args[args.index("--result") + 1]).write_text(json.dumps({"code": 0, "reason": "ok"}), encoding="utf-8")
        return True
    r_d = ef.run_on_desktop(sd, fake_sp, md, pythonw=Path("pythonw.exe"), sleep=lambda s: None)
    r_st = ef.run_on_desktop(sd, lambda *a: True, md, pythonw=Path("pythonw.exe"),
                             sleep=polls.append, stopping=lambda: len(polls) >= 2)
    class _H:
        closed = False
        def Close(self):  # noqa: N802
            self.closed = True
    h1, h2, rel = _H(), _H(), []
    sys.modules["win32event"] = types.SimpleNamespace(
        CreateMutex=lambda *a: h1, WaitForSingleObject=lambda h, ms: 0,
        WAIT_OBJECT_0=0, WAIT_ABANDONED=0x80, ReleaseMutex=rel.append,
    )
    with ef._single(1) as g1:
        pass
    sys.modules["win32event"].CreateMutex = lambda *a: h2
    sys.modules["win32event"].WaitForSingleObject = lambda h, ms: 0x102
    with ef._single(1) as g2:
        pass
    check("run_once, Watchdog grace, run_on_desktop & _single mutex", (
        ef.run_once(home, "t", "", probes=_Desk().probes(), single=lock(True)).code,
        ef.run_once(home, "t", md, probes=_Desk().probes(), single=lock(True)).code, (home / ef.RUNNING).exists(),
        ef.run_once(home, "t", md, probes=_Desk().probes(), single=lock(False)).code,
        ef.helper_alive(sd, [("pythonw.exe", 4242)]), ef.helper_alive(sd, [("notepad.exe", 4242)]), k_alive, killed,
        sp_c[0][0], sp_c[0][1][0], sp_c[0][1][1:3], sp_c[0][1][sp_c[0][1].index("--maaend") + 1], r_d.code,
        list((sd / "efstart").glob("result-*.json")), r_st.code, r_st.code in ef.RAN, len(polls),
        ef.STOPPED not in (ef.OK, ef.SETUP, ef.PRETASK, ef.LAUNCHER, ef.TIMED_OUT, ef.UNREADABLE, ef.BUSY),
        (g1, rel == [h1], h1.closed, g2, h2.closed),
    ), (ef.SETUP, ef.OK, False, ef.BUSY, True, False, [], [100], "pythonw.exe", str(sd / "efstart" / ef.TRAMPOLINE),
        ("--caller", "relay"), str(md), ef.OK, [], ef.STOPPED, False, 2, True, (True, True, True, False, True)))

    # 2. remove_preactions, launcher_for, maaend_launch & stored_override
    mas_e = {"id": "automas-endfield", "program": r"D:\endfield\Endfield.exe", "waitForExit": False}
    ours = {"id": "jw75pty", "customName": "▶️ 经官方启动器启动终末地（中继）", "enabled": True,
            "program": r"C:\py\pythonw.exe", "args": '"C:\\state\\efstart\\efstart.py" --caller maaend', "waitForExit": True}
    doc = {"instances": [{"name": "automas", "preActions": [dict(mas_e), dict(ours)]}]}
    ch, rem = ef.remove_preactions(doc)
    root, lroot, gdir, gexe = _launcher_tree(ef)
    h_dir = _write_files(root / "state" / "efstart", {"start-endfield.cmd": "@echo off\r\n"})
    cmd = h_dir / "start-endfield.cmd"
    (lroot / "1.6.0" / "Games.exe").unlink()
    no_ver = ef.launcher_for(gexe)
    (lroot / "1.6.0" / "Games.exe").write_text("")
    pre_cp = lambda fn: _maaend_copy(FX, lambda d_: _edit_json(d_ / "tasks" / "pretasks" / "LaunchGamePC.json", fn))  # noqa: E731
    plan, _ = ml.launch_plan(FX, "Win32-Front")
    refs = [
        ml.check(FX, "ADB"), ml.check(FX, ""), ml.check(BETA2, "Win32-Front"), ml.check(tmpdir() / "no", "Win32-Front"),
        ml.check(pre_cp(lambda j: j["option"]["LaunchGamePCResolution"]["cases"][0].update(name="1280*720")), "Win32-Front"),
        ml.check(pre_cp(lambda j: j["option"]["LaunchGamePCDisplayType"]["cases"].pop(0)), "Win32-Front"),
        ml.check(_maaend_copy(FX, lambda d_: _edit_json(
            d_ / "tasks" / "CloseGamePC.json",
            lambda j: j["option"]["CloseGamePCGameSettingResolution"]["pipeline_override"]["CloseGamePC"]["attach"].pop("ResolutionHeight"),
        )), "Win32-Front"),
        ml.check(_maaend_copy(FX, lambda d_: _edit_json(d_ / "interface.json", lambda j: j["import"].pop())), "Win32-Front"),
        *[ml.check(pre_cp(lambda j, _o=o, _v=v: j["option"][_o].update(default_case=_v)), "Win32-Front")
          for o, v in (("LaunchGamePCDisplayType", "Fullscreen"), ("LaunchGamePCResolution", "1920x1080"),
                       ("LaunchGamePCRegion", "Global"), ("LaunchGamePCLauncherPath", "Manual"))],
    ]
    mk_ov = lambda *ovs: {"instances": [{"id": f"i{n}", "tasks": [{"taskName": "__MXU_PRETASK__LaunchGamePC", "optionValues": ov}]} for n, ov in enumerate(ovs)]}  # noqa: E731
    ov_bad = [ml.stored_override(x) for x in (
        mk_ov({"LaunchGamePCDisplayType": {"type": "select", "caseName": "Fullscreen"}}),
        mk_ov({"LaunchGamePCResolution": {"type": "select", "value": "1920x1080"}}),
        mk_ov({}, {"LaunchGamePCRegion": {"type": "select", "caseName": "Global"}}),
        mk_ov({"LaunchGamePCLauncherPath": {"type": "select", "caseName": "Manual"}}),
        mk_ov({"LaunchGamePCDisplayType": "Window"}), None,
    )]
    check("remove_preactions, launcher_for, maaend_launch & stored_override", (
        ch, [a["id"] for a in rem], doc["instances"][0]["preActions"], ef.remove_preactions(doc),
        [n for n in ("rewrite_preactions", "restore", "_ensure_d3d11", "_toggle_d3d11", "D3D11_BOX_FROM_START", "box_brightness") if hasattr(ef, n)],
        Path(str(ef.launcher_for(gexe)).replace("\\", "/")), ef.launcher_for(str(cmd)),
        Path(str(ef.launcher_for(str(cmd), str(lroot / "1.6.0" / "Games.exe"))).replace("\\", "/")),
        ef.launcher_for(gexe, str(gdir / "Endfield.exe")), no_ver,
        (plan or {}).get("exec"), (plan or {}).get("args"), ml.executable(md, "agent/go-service"), ml.executable(tmpdir(), "agent/go-service"),
        ml.restore_override(FX), ml.check(FX, "Win32-Front"),
        bool(ml.launch_plan(pre_cp(lambda j: j["option"]["LaunchGamePCDisplayType"].update(default_case="Fullscreen")))[0]),
        all(refs), [texts.plain(v) for v in refs if texts.plain(v)],
        ml.stored_override({"instances": [{"tasks": []}]}),
        ml.stored_override(mk_ov({"LaunchGamePCGameSetting": {"type": "switch", "value": False}})),
        ml.stored_override(mk_ov({"LaunchGamePCDisplayType": {"type": "select", "caseName": "Window"},
                                  "LaunchGamePCResolution": {"type": "select", "caseName": "1280x720"},
                                  "LaunchGamePCRegion": {"type": "select", "caseName": "CN"},
                                  "LaunchGamePCLauncherPath": {"type": "select", "caseName": "Auto"}})),
        all(ov_bad), [texts.plain(v) for v in ov_bad if texts.plain(v)],
    ), (True, ["jw75pty"], [mas_e], (False, []), [], lroot / "Launcher.exe", None, lroot / "Launcher.exe", None, None,
        "agent/go-service", ["--pretask", "LaunchGamePC", MACHINE_ARGS], md / "agent" / "go-service.exe", None,
        (RESTORE, ""), "", True, True, [], "", "", "", True, []))

    # 3. efstart.install migration, ordering, idempotency, fallback alerts & _contract_after_update
    automas = _write_files(root / "automas", {
        "data/59da8762/Default/ConfigFile/mxu-MaaEnd.json": json.dumps(
            {"instances": [{"name": "automas", "tasks": [], "preActions": [dict(mas_e), dict(ours)]}]}
        ),
    })
    master = automas / "data" / "59da8762" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
    (h_dir / ef.TARGET).write_text(json.dumps({
        "game": gexe, "launcher": str(lroot / "Launcher.exe"), "cmd": str(cmd),
        "trampoline": str(h_dir / ef.TRAMPOLINE), "original": {"game_path": gexe, "wait_time": 60},
    }), encoding="utf-8")
    BEFORE = {"ControllerType": "Win32-Front", "LaunchMode": "Launcher", "Path": str(cmd), "LauncherPath": "", "WaitTime": 180,
              "SetResolution": False, "CloseOnFinish": True, "RestoreDisplayType": "Window", "RestoreResolution": "Off",
              "RestoreResolutionWidth": 1920, "RestoreResolutionHeight": 1080, "IfAutoUpdate": False}
    mas, writes, refuse = {"data": {"59da8762": {"Info": {"Name": "MaaEnd", "Path": str(FX)}, "Game": dict(BEFORE)}}}, [], set()

    def fmas(path, body=None, timeout=20):
        if path == "/api/queue/get":
            return {"code": 200, "data": {}}
        if path == "/api/scripts/get":
            return json.loads(json.dumps(mas))
        for k, v in body["data"]["Game"].items():
            if k in refuse:
                return {"code": 500, "message": "正在运行, 无法更新配置项"}
            writes.append((k, v))
            mas["data"][body["scriptId"]]["Game"][k] = v
        return {"code": 200}

    cfg, g = types.SimpleNamespace(state_dir=root / "state", automas_dir=automas, maaend_dir=None), mas["data"]["59da8762"]["Game"]
    with patched(commands, _mas=fmas):
        ok1, _ = ef.install(cfg, code_root=Path("C:/relay/versions/7"))
        tgt = json.loads((h_dir / ef.TARGET).read_text(encoding="utf-8"))
        nw1, mt1 = len(writes), master.read_text(encoding="utf-8")
        tramp_ok = repr(str(Path("C:/relay/versions/7"))) in (h_dir / ef.TRAMPOLINE).read_text(encoding="utf-8")
        ok2, n2 = ef.install(cfg, code_root=Path("C:/relay/versions/7"))
        nw2, mt2 = len(writes), master.read_text(encoding="utf-8")
        g["LaunchMode"] = "Client"
        ok_cl, mode_cl = ef.install(cfg, code_root=Path("C:/relay/versions/7"))[0], g["LaunchMode"]
        (lroot / "1.6.0" / "Games.exe").unlink()
        ok_ng = ef.install(cfg, code_root=Path("C:/relay/versions/7"))[0]
        mas["data"]["59da8762"]["Info"]["Path"] = str(BETA2)
        ok_b, nb = ef.install(cfg, code_root=Path("C:/relay/versions/7"))
        (lroot / "1.6.0" / "Games.exe").write_text("")
        lg_w = _WarnLog()
        boot_stages._endfield_launch(cfg, lg_w, "开机")
        boot_stages._endfield_launch(cfg, lg_w, "开机")
        check("efstart.install migration, idempotency, Client repair & BETA2 fallback", (
            ok1, g["Path"], g["WaitTime"], g["SetResolution"], g["RestoreDisplayType"], g["RestoreResolution"],
            writes.index(("RestoreResolution", "1920x1080")) < writes.index(("LaunchMode", "MaaEnd")),
            json.loads(mt1)["instances"][0]["preActions"], "cmd" in tgt, tgt["original"]["game_path"], tramp_ok,
            ok2, n2, nw2 == nw1, mt2 == mt1, (ok_cl, mode_cl), ok_ng,
            (ok_b, g["LaunchMode"], any(texts.ENDFIELD_NO_MAAEND_START in x for x in nb), any(texts.ENDFIELD_NO_LAUNCHER in x for x in nb)),
            texts.plain(texts.ENDFIELD_NO_MAAEND_START) + texts.plain(texts.ENDFIELD_NO_LAUNCHER),
            len(lg_w.warned), texts.ENDFIELD_NO_MAAEND_START in lg_w.warned[0],
        ), (True, gexe, 60, True, "Fullscreen", "1920x1080", True, [mas_e], False, gexe, True, True, [], True, True,
            (True, "MaaEnd"), True, (False, "Launcher", True, True), [], 2, True))

        for lbl, prep in (
            ("default Fullscreen", lambda: mas["data"]["59da8762"]["Info"].update(
                Path=str(pre_cp(lambda j: j["option"]["LaunchGamePCDisplayType"].update(default_case="Fullscreen"))))),
            ("stored Fullscreen", lambda: (
                mas["data"]["59da8762"]["Info"].update(Path=str(FX)),
                master.write_text(json.dumps(mk_ov({"LaunchGamePCDisplayType": {"type": "select", "caseName": "Fullscreen"}})), encoding="utf-8"),
            )),
            ("refused RestoreResolution", lambda: (
                mas["data"]["59da8762"]["Info"].update(Path=str(FX)), master.write_text(mt1, encoding="utf-8"), refuse.add("RestoreResolution"),
            )),
        ):
            g.update({**BEFORE, "Path": gexe, "WaitTime": 60})
            prep()
            of, nf = ef.install(cfg, code_root=Path("C:/relay/versions/7"))
            refuse.clear()
            check(f"fallback {lbl}", (of, g["LaunchMode"], any(texts.ENDFIELD_NO_MAAEND_START in x for x in nf)), (False, "Launcher", True))
        master.write_text(json.dumps(mk_ov({
            "LaunchGamePCDisplayType": {"type": "select", "caseName": "Window"},
            "LaunchGamePCGameSetting": {"type": "switch", "value": False},
        })), encoding="utf-8")
        check("stored Window allows MaaEnd", (ef.install(cfg, code_root=Path("C:/relay/versions/7"))[0], g["LaunchMode"]), (True, "MaaEnd"))

    seen_i, lg_c = [], _WarnLog()
    with patched(selfcheck, report_contract=lambda *a, **k: None), patched(commands, mas_up=lambda: True):
        with patched(ef, install=lambda c, **k: seen_i.append(c) or (True, [])):
            boot_stages._contract_after_update("CFG", None, _WarnLog(), "v5.7.0-beta.4")
        with patched(ef, install=lambda c, **k: (False, ["一句"])):
            boot_stages._contract_after_update("CFG", None, lg_c, "v5.7.0-beta.4")
    check("_contract_after_update install hook", (seen_i, len(lg_c.warned)), (["CFG"], 1))

    # 4. start_via_maaend & collect_retry._bring_up_and_run / maybe_run
    w0, w_op, w_nx = _Desk(), _Desk(game=True), _Desk()
    r0, r_op = ef.start_via_maaend(md, w0.probes()), ef.start_via_maaend(md, w_op.probes())
    r_fl, r_to = ef.start_via_maaend(md, _Desk(code=1).probes()), ef.start_via_maaend(md, _Desk(code=None).probes())
    r_nx = ef.start_via_maaend(_maaend_copy(FX, lambda d_: (d_ / "agent" / "go-service.exe").unlink()), w_nx.probes())
    r_b2 = ef.start_via_maaend(BETA2, _Desk().probes())
    check("start_via_maaend wake/kill/exit/timeout/setup", (
        r0.code, w0.events, [e[0] for e in w_op.events], r_op.code,
        (r_fl.code, r_fl.code in ef.RAN), (r_to.code, r_to.code in ef.RAN),
        (r_nx.code, r_nx.code in ef.RAN, w_nx.events), r_b2.code, texts.plain(r_b2.reason),
    ), (ef.OK, [("wake",), ("run", [str(md / "agent" / "go-service.exe"), "--pretask", "LaunchGamePC", MACHINE_ARGS], str(md), 240)],
        ["kill", "wake", "run"], ef.OK, (ef.PRETASK, True), (ef.TIMED_OUT, True), (ef.SETUP, False, []), ef.SETUP, []))

    CLOSE_LN = ('[2026-10-17 11:33:31.200][INF][Px1][Tx2][Utils/EventDispatcher.hpp][L65][MaaNS::EventDispatcher::notify] '
                '!!!OnEventNotify!!! [handle=true] [msg=Tasker.Task.{}] '
                '[details={{"entry":"CloseGamePC","hash":"","task_id":200000002,"uuid":""}}]')

    class _MXU:
        def __init__(self, d_, close="Succeeded"):
            self.d, self.close, self.calls = d_, close, []
            _write_files(d_, {"debug/maafw.log": ""})

        def __call__(self, path, body=None, timeout=30):
            self.calls.append((path, body))
            if path == "/maa/state":
                return {"instances": {"automas": {"connected": True, "resource_loaded": True, "is_running": False}}}
            if path.startswith("/maa/windows"):
                return [{"handle": 4242}]
            if path.endswith("/tasks/start") and body["tasks"][0]["entry"] == "CloseGamePC" and self.close:
                with (self.d / "debug" / "maafw.log").open("a", encoding="utf-8") as fh:
                    fh.write(CLOSE_LN.format(self.close) + "\n")
            return {}

        def entries(self):
            return [(p.rsplit("/", 1)[-1], b["tasks"][0]["entry"] if p.endswith("/tasks/start") else None)
                    for p, b in self.calls if p.endswith(("/tasks/start", "/agent/stop"))]

    def run_retry(d_, mxu, started=None):
        sr_, spr_, gr_ = [], [], {}
        with patched(cr, _running=lambda n: {"MaaEnd.exe"}, _wait=lambda p, s, step=3.0: bool(p()),
                     api=mxu, mxu_port=lambda _: 12701,
                     time=types.SimpleNamespace(sleep=lambda s: None, strftime=lambda f: "00:00:00", time=lambda: 0)), \
             patched(ef, run_on_desktop=lambda sd_, sp_, *a, **k: sr_.append((sd_,) + a) or (started or ef.Result(ef.OK, "ok"))):
            _, nr_ = cr._bring_up_and_run(d_, ["AutoCollectRoute15"], {}, spawn=lambda e, c, a: spr_.append(e),
                                          timeout=10, evidence=gr_, state_dir="SD")
        return sr_, spr_, nr_, gr_

    mxu = _MXU(md)
    sr, spr, nr, gr = run_retry(md, mxu)
    cb = next((b for p, b in mxu.calls if p.endswith("/tasks/start") and b["tasks"][0]["entry"] == "CloseGamePC"), None)
    _, _, n_cf, g_cf = run_retry(_maaend_copy(FX), _MXU(_maaend_copy(FX), close="Failed"))
    _, _, n_pf, g_pf = run_retry(_maaend_copy(FX), _MXU(_maaend_copy(FX)), ef.Result(ef.PRETASK, "退出码 1"))
    _, _, n_sf, g_sf = run_retry(_maaend_copy(FX), _MXU(_maaend_copy(FX)), ef.Result(ef.SETUP, "没装好"))
    s_nr, _, n_nr, _ = run_retry(_maaend_copy(FX, lambda d_: _edit_json(d_ / "interface.json", lambda j: j["import"].pop())),
                                 _MXU(_maaend_copy(FX)))
    zh, mr_res = json.loads((fx_dir(HERE, "fixtures") / "collect-retry-2026-09-11" / "zh_cn.json").read_text(encoding="utf-8")), []
    for not_r in (True, False):
        sd_m, sent_m, h_m = tmpdir(), [], Grab()
        eng = types.SimpleNamespace(
            cfg=types.SimpleNamespace(state_dir=sd_m, maaend_dir=str(sd_m), history_dir=str(sd_m), automas_dir=None),
            state=types.SimpleNamespace(read_ledger=lambda d_: [], mark_incomplete=lambda *a: True, clear_incomplete_items=lambda *a: True),
            notifier=types.SimpleNamespace(send=lambda t, b, **kw: sent_m.append((t, kw.get("alert", False))) or []),
            _scripts_running=lambda: False,
        )
        cr.log.addHandler(h_m)
        try:
            with patched(cr, latest_gathering_run=lambda *a: ({"run_id": "r1"}, ["AutoCollectRoute15"]), _locale=lambda _: zh,
                         run_retry=lambda *a, evidence=None, _nr=not_r, **k: (
                             evidence.__setitem__("not_restored", "没写回") if (_nr and evidence is not None) else None,
                             ({"AutoCollectRoute15": True}, ""))[1]):
                cr.maybe_run(eng, now=datetime(2026, 10, 17, 21, 0).astimezone(), day="2026-10-17")
        finally:
            cr.log.removeHandler(h_m)
        mr_res.append((len([x for x in h_m.lines if "全屏" in x]), sent_m))
    check("collect_retry fullscreen restore & maybe_run", (
        sr, spr, mxu.entries(), json.loads(cb["tasks"][0]["pipeline_override"]),
        [a["child_exec"] for a in cb["agent_configs"]], nr, gr.get("not_restored"),
        "没改回全屏" in n_cf and bool(g_cf.get("not_restored")) and not texts.plain(n_cf),
        "没改回全屏" in n_pf and bool(g_pf),
        "没改回全屏" not in n_sf and g_sf == {} and n_sf == "游戏没经官方启动器开起来：没装好",
        s_nr == [] and bool(n_nr), mr_res,
    ), ([("SD", md)], [], [("start", "AutoCollectSchedule"), ("stop", None), ("start", "CloseGamePC"), ("stop", None)],
        RESTORE, ["agent/go-service", "agent/cpp-algo"], "", None, True, True, True, True,
        [(1, [(texts.COLLECT_RETRY_OK, True)]), (0, [(texts.COLLECT_RETRY_OK, True)])]))


# ------------------------------------------------------------ 7. AUTO-MAS keeper, boot revival & single alarm

def _part_automas_keeper_and_boot():
    """AUTO-MAS backend match (vs OK-WW & no-wmic), ensure_automas grace/kill/stop, single boot alarm & wrap-up."""
    _stub_win32(*WIN32_COM)
    import app_main
    import boot_stages
    from ark_relay.core import texts, winproc as _wp
    from ark_relay.core.config import RunRecord, SERVER_TZ
    from ark_relay.core.notify import route_of
    from ark_relay.features import automas_keeper as keeper, commands, errwatch, handle, okww_overlay, phone, preupdate, selfcheck

    line = (fx_dir(HERE, "fixtures") / "okww_argv_20261012.log").read_text(encoding="utf-8")
    okww_sc = ast.literal_eval(re.search(r"(\[.*?\])", line).group(1))[0]
    okww_cmd = rf"D:\ark\okww\data\apps\ok-ww\python\python.exe {okww_sc}"
    be_cmd = r"D:\ark\automas\runtime\environment\venv\Scripts\python.exe main.py"
    opened: list[int] = []
    keeper.win32api.OpenProcess = lambda a, i, pid: (
        opened.append(pid), (_ for _ in ()).throw(OSError("denied")) if pid == 4100 else f"handle:{pid}")[1]
    with patched(commands, mas_up=lambda: (_ for _ in ()).throw(AssertionError("readable"))):
        keeper._python_processes = lambda: [(25244, okww_cmd)]
        c1 = (okww_sc.endswith("main.py"), keeper._automas_running(), keeper._automas_handle(), list(opened))
        keeper._python_processes = lambda: [(25244, okww_cmd), (5088, be_cmd)]
        c2 = (keeper._automas_running(), keeper._automas_handle())
        keeper._python_processes = lambda: [(6000, "d:/ARK/AutoMAS/repo/Main.py")]
        c3 = keeper._automas_running()
        keeper._python_processes = lambda: [(4100, be_cmd), (5088, be_cmd)]
        c4 = keeper._automas_handle()
    no_wmic = []
    for procs, up in (
        (None, False), (None, True), ([(4132, r'"C:\Py\python.exe" C:\x.py')], True),
        ([(21932, r'"D:\ark\automas\runtime\python.exe" D:\ark\automas\repo\main.py')], False),
    ):
        with patched(keeper, _python_processes=lambda _p=procs: _p), patched(commands, mas_up=lambda _u=up: _u):
            no_wmic.append(keeper._automas_running())
    check("backend match vs OK-WW, OpenProcess fallback & no-wmic", (c1, c2, c3, c4, no_wmic),
          ((True, False, None, []), (True, "handle:5088"), True, "handle:5088", [False, True, False, True]))

    clk, revived, levels = [0.0], [], _capture(app_main.log, Rows())
    loud = lambda: [m.splitlines()[0] for lv, m in levels.rows if lv in ("WARNING", "ERROR")]  # noqa: E731
    with patched(boot_stages.time, sleep=lambda s: clk.__setitem__(0, clk[0] + s), monotonic=lambda: clk[0]), \
         patched(boot_stages, _revive_automas=lambda: revived.append(clk[0])):
        for lbl, sh, api_at, stop_at, pwr, w_ok, w_rev, w_sub in (
            ("shell up, api 30s", True, 30, None, False, True, [], None),
            ("shell up, api never", True, 10**9, None, False, False, [150.0], "AUTO-MAS 拉起后 120 秒内接口仍不通"),
            ("shell up, api 170s", True, 170, None, False, True, [150.0], "窗口开着、等了 150 秒还没应答"),
            ("shell absent, api 20s", False, 20, None, False, True, [0.0], "AUTO-MAS 已"),
            ("stop after revive", False, 10**9, 9, False, False, [0.0], "服务就停了"),
            ("poweroff after revive", False, 10**9, 9, True, False, [0.0], ""),
            ("stop during grace", True, 10**9, 9, False, False, [], None),
            ("stop shell absent", False, 10**9, 0, False, False, [], None),
            ("api already up", True, 0, None, False, True, [], None),
        ):
            clk[0] = 0.0
            revived.clear()
            levels.rows.clear()
            errwatch._relay_poweroff[0] = lambda _p=pwr: _p
            with patched(boot_stages, shell_running=lambda _s=sh: _s,
                         _stop_requested=(lambda _st=stop_at: clk[0] >= _st) if stop_at is not None else (lambda: False)), \
                 patched(commands, mas_up=lambda _a=api_at: clk[0] >= _a):
                ok = boot_stages.ensure_automas(timeout=120, grace=150)
            errwatch._relay_poweroff[0] = lambda: False
            ld = loud()
            check(f"ensure_automas {lbl}", (
                ok, (revived == w_rev) if not w_rev else (len(revived) == 1 and revived[0] >= w_rev[0]),
                (ld == [] if w_sub == "" else (len(ld) == 1 and w_sub in ld[0]) if w_sub else True),
            ), (w_ok, True, True))
            if lbl == "shell absent, api 20s":
                check("revival WARNING plain & selfcheck", (
                    texts.plain(ld[0]), ld[0].endswith("秒）"),
                    any("重开后起来了" in x for x in selfcheck.daily_lines("2026-09-30", "09-30 08:40:10 WARNING  ark.service  " + ld[0])),
                ), ([], True, True))

    ran: list[str] = []
    with patched(boot_stages, _stop_requested=lambda: False), patched(boot_stages.time, sleep=lambda s: None), \
         patched(_wp, terminate_by_name=lambda n, *, tree=False, timeout=10.0: (ran.append(f"kill:{','.join(n)}:tree={tree}"), (True, ""))[1],
                 terminate_pid=lambda p, *, expected_name=None, tree=False, timeout=10.0: (ran.append(f"pid:{p}"), (True, ""))[1],
                 any_running=lambda n: (_wp.ProcState.GONE, set()), pid_state=lambda p: _wp.ProcState.GONE), \
         patched(boot_stages.subprocess, run=lambda cmd, **kw: (ran.append(" ".join(cmd)), types.SimpleNamespace(returncode=0, stdout=b""))[1]):
        boot_stages._revive_automas()

    rec, clk[0] = _capture(logging.getLogger(errwatch.ARK), _LogGrab()), 0.0

    class _FakeBox:
        def __init__(self, t, pin, sd, cos=None, cmd_cos=None):
            self.topic, self.cos, self.enabled, self.quota, self.last_error = t, cos, True, phone.Quota(sd), ""
            self._publish_lock = contextlib.nullcontext()
        def publish(self, b): return True
        def fetch(self): return []
        def dispatch_backlog(self, cmds, on_cmd, **kw): return 0
        def listen(self, on_cmd, stop, on_backlog): pass

    def _mk_cmd(*a, **k):
        fn = lambda b: None  # noqa: E731
        fn.drain = lambda: None
        return fn

    with patched(boot_stages.time, sleep=lambda s: clk.__setitem__(0, clk[0] + s), monotonic=lambda: clk[0]), \
         patched(commands, mas_up=lambda: False), \
         patched(boot_stages, shell_running=lambda: False, _revive_automas=lambda: None, _stop_requested=lambda: False), \
         patched(phone, Mailbox=_FakeBox, Heartbeat=FakeHb, state_payload=lambda c, s: {"at": 1}, _make_phone_cmd=_mk_cmd):
        notes, lg = Notes5(), logging.getLogger("ark.test_preupdate")
        phone._start_phone_channel(
            types.SimpleNamespace(stop_event=None),
            types.SimpleNamespace(phone_topic="t", phone_pin="8964", state_dir=tmpdir(),
                                  cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region=""),
            types.SimpleNamespace(scripts_running=lambda: False, _started_at=datetime.now(timezone.utc)), notes, lg,
        )
        time.sleep(0.05)
        down = [t for t, _, a in notes.sent if a and "AUTO-MAS" in t]
        ew_l = [r.getMessage() for r in rec.records if r.levelno >= logging.WARNING
                and not getattr(r, errwatch.PUSHED, False)
                and "AUTO-MAS" in r.getMessage()]
        has_err = any("秒内接口仍不通" in r.getMessage() for r in rec.records)
        rec.records.clear()
        ensured, marks, asked, real_ens, t0 = [], [], {"automas": 0, "okww": 0}, boot_stages.ensure_automas, clk[0]
        with patched(boot_stages, ensure_automas=lambda *a, **k: ensured.append(1) or real_ens(*a, **k),
                     _seconds_to_next_queue=lambda d, n: 3600.0), \
             patched(preupdate, wanted_today=lambda *a, **k: True, should_run=lambda *a, **k: True,
                     mark_run=lambda sd, n, clean: marks.append(clean),
                     run_automas=lambda *a, problems=None, **k: asked.__setitem__("automas", asked["automas"] + 1) or "",
                     run_okww=lambda *a, problems=None, **k: asked.__setitem__("okww", asked["okww"] + 1) or ""), \
             patched(okww_overlay, retry_pending=lambda *a, **k: None, drift_line=lambda *a, **k: ""):
            notes2 = Notes5()
            boot_stages._stage_preupdate(types.SimpleNamespace(automas_dir=None, okww_dir=Path("okww"), state_dir=None), notes2, lg)

    td = _write_files(tmpdir(), {"MaaEnd-06-32-49.log": "MaaEnd 没有可执行任务，请检查任务配置, 无日志记录"})
    rec_run = RunRecord(
        run_id="2026-09-17/endfield/MaaEnd-06-32-49", script="MaaEnd", user="endfield",
        started=datetime(2026, 9, 17, 10, 32, 49, tzinfo=SERVER_TZ),
        finished=datetime(2026, 9, 17, 10, 32, 49, tzinfo=SERVER_TZ),
        ok=True, raw={"maaend_result": "[自动采集] MaaEnd 没有可执行任务，请检查任务配置"}, log_path=td / "MaaEnd-06-32-49.log",
    )
    check("_revive_automas, single boot alarm & wrap-up outcome", (
        ran.index("kill:AUTO-MAS.exe:tree=True") < ran.index("kill:auto-mas-runtime.exe:tree=True"),
        ran[-2].startswith("schtasks /end") and ran[-1].startswith("schtasks /run"),
        texts.plain(texts.automas_boot_down_body()), route_of(texts.AUTOMAS_DOWN, alert=True),
        down, ew_l, has_err, ensured, clk[0] - t0, asked, any("仍不通" in r.getMessage() for r in rec.records),
        [t for t, _, a in notes2.sent if a and t.startswith(texts.unconfirmed("预更新", 1)[:6])], marks,
        handle.MAAEND_NOTHING_TO_RUN in handle.MAAEND_NOTHING_TO_RUN_LOG,
        handle._verify_outcome(types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=td, automas_dir=td, maa_dir=td)), rec_run),
    ), (True, True, [], "group", [texts.AUTOMAS_DOWN], [], True, [], 0.0, {"automas": 0, "okww": 1}, False,
        [texts.unconfirmed("预更新", 1)], [False], True, None))


# ------------------------------------------------------------ 8. AUTO-MAS venv hooks: jobfix & training_first

def _part_automas_venv_hooks():
    """automas_keeper.heal (base Python Lib sitecustomize.py + legacy .pth cleanup) & hooks."""
    import app_main
    import boot_stages
    from ark_relay.features import automas_keeper as jf, selfcheck

    # 1. Payload integrity, base Python Lib heal lifecycle, legacy site-packages cleanup & sitecustomize backend guard
    bare, root = tmpdir(), tmpdir()
    py_home = root / "runtime" / "environment" / "python" / "cpython-3.12.13-windows-x86_64-none"
    py_lib = py_home / "Lib"
    py_lib.mkdir(parents=True)
    site_pkg = root.joinpath(*jf.SITE_PACKAGES)
    site_pkg.mkdir(parents=True)
    (root.joinpath(*jf.PYVENV_CFG)).write_text(f"home = {py_home}\ninclude-system-site-packages = false\n", encoding="utf-8")
    # Seed legacy unrecorded .pth / .py in venv/Lib/site-packages that break runtime v0.1.32 workspace.verify
    (site_pkg / "zz_automas_job_fix.pth").write_bytes(b"import zz_automas_job_fix\n")
    (site_pkg / "zz_automas_training_first.py").write_bytes(b"# old\n")

    w_all = jf.heal(root)
    os.utime(py_lib / "zz_automas_job_fix.py", (1_000_000, 1_000_000))
    w_id = jf.heal(root)
    mt_ok = (py_lib / "zz_automas_job_fix.py").stat().st_mtime == 1_000_000
    (py_lib / "sitecustomize.py").write_bytes(b"# tampered\n")
    w_one = jf.heal(root)
    (py_lib / "zz_automas_job_fix.py").unlink()
    with mock.patch.object(jf, "atomic_write_bytes", lambda path, data: path.write_bytes(data[:-1])):
        err_rb = _raised(jf.heal, root)

    # Verify sitecustomize.py only loads hooks for AUTO-MAS backend (never python_probe / uv)
    sc_src = jf.payload("sitecustomize.py").decode()
    sc_ns: dict = {}
    exec(compile(sc_src.split("\n_load_hooks()")[0], "sitecustomize.py", "exec"), sc_ns)
    with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(sys, "argv", ["-c"]):
        probe_loads = sc_ns["_is_automas_backend"]()
    with mock.patch.dict(os.environ, {"AUTO_MAS_SUPERVISED": "1"}, clear=True), mock.patch.object(sys, "argv", ["-c"]):
        sup_loads = sc_ns["_is_automas_backend"]()
    with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(sys, "argv", [r"D:\ark\automas\repo\main.py"]):
        argv_loads = sc_ns["_is_automas_backend"]()

    lg = logging.getLogger("ark.test_preupdate")
    lg.propagate = False
    lines = _capture(lg, Grab2(), logging.INFO).recs
    boot_stages._stage_automas_jobfix(types.SimpleNamespace(automas_dir=root), lg)
    r_heal = list(lines)
    lines.clear()
    for c_ in (types.SimpleNamespace(automas_dir=root), types.SimpleNamespace(automas_dir=None), types.SimpleNamespace()):
        boot_stages._stage_automas_jobfix(c_, lg)
    r_sil = list(lines)
    boot_stages._stage_automas_jobfix(types.SimpleNamespace(automas_dir=bare), lg)
    r_nv = list(lines)
    lines.clear()
    (py_lib / "zz_automas_job_fix.py").unlink()
    with mock.patch.object(jf, "atomic_write_bytes", mock.Mock(side_effect=PermissionError(13, "denied"))):
        boot_stages._stage_automas_jobfix(types.SimpleNamespace(automas_dir=root), lg)
    r_pm = list(lines)
    lines.clear()
    with mock.patch.object(selfcheck, "report_contract", lambda *a: None), \
         mock.patch.object(boot_stages, "_endfield_launch", lambda *a: None):
        boot_stages._contract_after_update(types.SimpleNamespace(automas_dir=root), None, lg, "v5.2.0")
    check("payload hashes/imports, base Python Lib heal lifecycle, legacy cleanup & _stage_automas_jobfix", (
        hashlib.sha256(jf.payload("zz_automas_job_fix.py")).hexdigest(),
        sc_ns["HOOK_MODULES"],
        (probe_loads, sup_loads, argv_loads),
        [sorted([n.names[0].name for n in ast.parse(jf.payload(fn).decode()).body if isinstance(n, ast.Import)]
                + [n.module for n in ast.parse(jf.payload(fn).decode()).body if isinstance(n, ast.ImportFrom)])
         for fn in ("sitecustomize.py", "zz_automas_job_fix.py", "zz_automas_training_first.py", "zz_automas_launcher_popup.py")],
        (jf.site_dir(None), jf.heal(None), jf.site_dir(bare), jf.heal(bare)),
        w_all,
        any((site_pkg / n).exists() for n in jf.LEGACY_SITE_FILES),
        [(py_lib / n).read_bytes() == jf.payload(n) for n in jf.FILES], w_id, mt_ok, w_one, "读回来不一样" in err_rb,
        [(lv, "补回去了" in m and "zz_automas_job_fix.py" in m) for lv, m in r_heal], r_sil,
        [(lv, "没地方放" in m) for lv, m in r_nv], [(lv, "没能放好" in m and "拒绝访问" in m) for lv, m in r_pm],
        (py_lib / "zz_automas_job_fix.py").read_bytes() == jf.payload("zz_automas_job_fix.py"),
        any("调度程序升级到 v5.2.0 后" in m for _, m in lines),
    ), ("ae909e99f639eb6d69622010ffe5be0e9b2b29c627852c18a4e6f8666a907a58",
        ("zz_automas_job_fix", "zz_automas_training_first", "zz_automas_launcher_popup"),
        (False, True, True),
        [["os", "sys"], ["datetime", "os", "sys"], ["copy", "datetime", "os", "sys"], ["datetime", "os", "re", "shutil", "sys", "time"]],
        (None, [], None, []),
        ["清理旧残留:zz_automas_job_fix.pth", "清理旧残留:zz_automas_training_first.py", *jf.FILES],
        False,
        [True] * 4, [], True, ["sitecustomize.py"], True,
        [(logging.INFO, True)], [], [(logging.WARNING, True)], [(logging.WARNING, True)], True, True))

    # 2. zz_automas_training_first: add_training_first, _install(io) & meta_path finder
    tf_src, BOOT, notes = jf.payload("zz_automas_training_first.py").decode(), "\ntry:\n    for _m in IO_MODULES:", []
    fake_app, fake_utils = types.ModuleType("app"), types.ModuleType("app.utils")
    fake_utils.get_logger = lambda n: types.SimpleNamespace(info=lambda t: notes.append((n, t)), warning=lambda t: notes.append((n, t)))
    fake_app.utils = fake_utils
    sys.modules["app"], sys.modules["app.utils"] = fake_app, fake_utils
    ns_tf: dict = {}
    exec(compile(tf_src.split(BOOT)[0], "zz_automas_training_first.py", "exec"), ns_tf)

    rooms = [{"Room": r} for r in ("Mfg", "Trade", "Control", "Power", "Reception", "Office", "Dorm", "Processing", "Training")]
    infrast = {"$type": "InfrastTask", "Mode": "Normal", "UsesOfDrones": "Money", "ContinueTraining": True,
               "FiammettaTarget2": "可露希尔", "RoomList": rooms, "Name": "基建换班", "IsEnable": True, "TaskType": "Infrast"}
    start = {"$type": "StartUpTask", "Name": "开始唤醒", "IsEnable": True, "TaskType": "StartUp"}
    recruit = {"$type": "RecruitTask", "Name": "自动公招", "IsEnable": True, "TaskType": "Recruit"}
    mk_q = lambda *ts: {"Configurations": {"Default": {"TaskQueue": [copy.deepcopy(t) for t in ts]}}}  # noqa: E731

    d_tf = mk_q(start, infrast, recruit)
    ok_ins = ns_tf["add_training_first"](d_tf)
    q_tf = d_tf["Configurations"]["Default"]["TaskQueue"]
    skips = [ns_tf["add_training_first"](mk_q(start, {**infrast, **ch})) for ch in (
        {"IsEnable": False}, {"Mode": "Custom"}, {"ContinueTraining": False},
        {"RoomList": [r for r in rooms if r["Room"] != "Training"]},
        {"RoomList": [{**r, "IsEnabled": r["Room"] != "Training"} for r in rooms]},
    )]
    d_on = mk_q(start, {**infrast, "RoomList": [{**r, "IsEnabled": r["Room"] in ("Trade", "Training")} for r in rooms]})
    whys = []
    for pl in (mk_q(start, {**infrast, "ContinueTraining": False}), mk_q(start, recruit),
               mk_q(start, {**infrast, "IsEnable": False}, {**infrast, "Name": "基建二", "Mode": "Custom"})):
        w_: list[str] = []
        ns_tf["add_training_first"](pl, w_)
        whys.append(w_)
    check("training_first insert, skip matrix & why reasons", (
        ns_tf["NAME"], ok_ins, [t["Name"] for t in q_tf], q_tf[1]["RoomList"],
        (q_tf[1]["ContinueTraining"], q_tf[1]["Mode"], q_tf[1]["$type"], q_tf[1]["IsEnable"]),
        q_tf[2] == infrast, ns_tf["add_training_first"](d_tf), skips,
        ns_tf["add_training_first"](d_on), d_on["Configurations"]["Default"]["TaskQueue"][1]["RoomList"],
        ns_tf["add_training_first"]({"Configurations": {}}), ns_tf["add_training_first"]("x"), whys,
    ), ("训练室先续练", True, ["开始唤醒", "训练室先续练", "基建换班", "自动公招"], [{"Room": "Training"}],
        (True, "Normal", "InfrastTask", True), True, False, [False] * 5, True, [{"Room": "Training", "IsEnabled": True}],
        False, False, [["基建任务「基建换班」没开继续专精"], ["任务队列里没有基建任务"],
                       ["基建任务「基建换班」没开；基建任务「基建二」不是常规模式（Custom）"]]))

    written, io_m = [], types.ModuleType("app.utils.common.io")
    io_m.write_file = lambda p, d, *a, **kw: written.append((str(p), json.loads(json.dumps(d))))
    def mk_c(mod, bound=None):
        g_ = {"__name__": mod, "io": io_m, "write_file": bound}
        exec("def run(p, d):\n    " + ("write_file(p, d)\n" if bound else "io.write_file(p, d)\n"), g_)
        return g_["run"]
    maa_cfg = Path("ark/maa/config/gui.new.json")
    last_n = lambda: [t["Name"] for t in written[-1][1]["Configurations"]["Default"]["TaskQueue"]]  # noqa: E731
    ns_tf["_install"](io_m)
    pre_n, hook_r = list(notes), []
    for fn, pa in (
        (mk_c("maa_adapter.tasks.auto_proxy"), maa_cfg), (mk_c("app.task.MAA.AutoProxy"), maa_cfg),
        (mk_c("app.task.MAA.AutoProxy", io_m.write_file), maa_cfg), (mk_c("maa_adapter.tasks.auto_proxy"), str(maa_cfg)),
        (mk_c("maa_adapter.tasks.session"), maa_cfg),
        (mk_c("maa_adapter.tasks.auto_proxy"), Path("data/s/u/ConfigFile/gui.new.json")),
        (mk_c("maa_adapter.tasks.auto_proxy"), maa_cfg.parent / "gui.json"),
    ):
        fn(pa, mk_q(start, infrast))
        hook_r.append(last_n())
    mk_c("maa_adapter.tasks.auto_proxy")(maa_cfg, mk_q(start, {**infrast, "RoomList": [{"Room": "Trade"}]}))
    ns_tf["_install"](io_m)
    mk_c("maa_adapter.tasks.auto_proxy")(maa_cfg, mk_q(start, infrast))
    sk_n, dup_n = notes[-2][1], last_n()
    ns_tf["add_training_first"] = lambda p, why=None: 1 / 0
    mk_c("maa_adapter.tasks.auto_proxy")(maa_cfg, {"a": 1})
    ns_tf["_install"](types.ModuleType("app.utils.io"))
    ns_tf["_flush"]()

    YES, NO = ["开始唤醒", "训练室先续练", "基建换班"], ["开始唤醒", "基建换班"]
    for k in ("app", "app.utils"):
        sys.modules.pop(k, None)
    with tempfile.TemporaryDirectory() as tmp:
        _write_files(Path(tmp), {
            "app/__init__.py": "", "app/utils/common/__init__.py": "",
            "app/utils/__init__.py": "import types\nOUT = []\ndef get_logger(n): return types.SimpleNamespace(info=lambda t: OUT.append((n, t)))\n",
            "app/utils/common/io.py": "GOT = []\ndef write_file(p, d): GOT.append(d)\n",
        })
        sys.path.insert(0, tmp)
        before_mp = list(sys.meta_path)
        try:
            ns4: dict = {"__name__": "zz_automas_training_first"}
            exec(compile(tf_src, "zz_automas_training_first.py", "exec"), ns4)
            f1, rio = sys.meta_path[0] is ns4["_finder"], importlib.import_module("app.utils.common.io")
            g4 = {"__name__": "maa_adapter.tasks.auto_proxy", "io": rio}
            exec("def run(p, d):\n    io.write_file(p, d)\n", g4)
            g4["run"](maa_cfg, mk_q(start, infrast))
            mp_res = (f1, getattr(rio.write_file, "_training_first", False), ns4["_finder"] in sys.meta_path,
                      [t["Name"] for t in rio.GOT[-1]["Configurations"]["Default"]["TaskQueue"]],
                      [t[:4] for _, t in importlib.import_module("app.utils").OUT])
        finally:
            sys.path.remove(tmp)
            sys.meta_path[:] = before_mp
            for k in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
                sys.modules.pop(k, None)
    check("training_first io hook, error passthrough & meta_path finder", (
        pre_n, hook_r, [t[:4] for _, t in notes[:2]], {n for n, _ in notes}, sk_n, dup_n, written[-1],
        notes[-2][1].startswith("处理「训练室先续练」时出错 ZeroDivisionError"), notes[-1][1], mp_res,
    ), ([], [YES, YES, YES, YES, NO, NO, NO], ["已挂上：", "基建换班"], {"训练室先续练"},
        "没插「训练室先续练」：基建任务「基建换班」的房间里没勾训练室", YES, (str(maa_cfg), {"a": 1}), True,
        "没挂上：app.utils.io 里找不到 write_file，这一趟不会插「训练室先续练」", (True, True, False, YES, ["已挂上：", "基建换班"])))

    # 3. zz_automas_launcher_popup (#290): 鸣潮 4.0 更新游戏提醒(全量/精简)自动确认 + 进度条遮字防掉帧 + 真实进度心跳
    lp_src = jf.payload("zz_automas_launcher_popup.py").decode()
    ns_lp: dict = {}
    exec(compile(lp_src.split("\ntry:\n    for _m in LAUNCHER_MODULES:")[0], "zz_automas_launcher_popup.py", "exec"), ns_lp)
    ocr_0948 = [
        ("更新游戏提醒", (565, 317, 158, 23)),
        ("游戏已支持全量/精简资源更新，", (564, 394, 298, 20)),
        ("下载资源", (566, 452, 82, 20)),
        ("全量", (587, 512, 52, 26)),
        ("30.34GB", (826, 512, 103, 27)),
        ("精简", (990, 510, 55, 30)),
        ("16.84GB", (1232, 513, 101, 23)),
        ("开始更新", (1249, 754, 81, 24)),
        ("高清", (1770, 887, 42, 18)),
        ("更新", (1626, 940, 64, 33)),
    ]
    ocr_busy_1 = [("高清=", (1766, 884, 70, 24)), ("下载中", (1591, 937, 145, 40)), ("11.3MB/s(1.1GB/30.3GB)3.75%", (1521, 1008, 323, 23))]
    ocr_busy_drop = [("高清=", (1767, 883, 69, 25)), ("00:43:153.88%", (1685, 1010, 159, 19))]
    ocr_busy_2 = [("高清=", (1766, 884, 70, 24)), ("下载中", (1591, 937, 145, 40)), ("11.2MB/s(3.5GB/30.3GB)11.61%", (1510, 1010, 334, 19))]

    plan_full = ns_lp["find_update_confirm_plan"](ocr_0948, free_bytes=int(116.69 * (1024 ** 3)))
    plan_lite = ns_lp["find_update_confirm_plan"](ocr_0948, free_bytes=int(24.0 * (1024 ** 3)))
    plan_none = ns_lp["find_update_confirm_plan"]([("高清", (1770, 887, 42, 18)), ("更新", (1626, 940, 64, 33))], free_bytes=10 ** 11)

    lp_clock = [100.0]
    lp_free = [int(116.69 * (1024 ** 3))]
    lp_clicks, lp_logs, lp_frames = [], [], [ocr_0948, ocr_busy_1, ocr_busy_drop, ocr_busy_1, ocr_busy_2]
    fake_ls = types.ModuleType("app.task.Okww.tools.launcher_start")
    fake_ls._ACTION_ROI = (1240, 820, 1920, 1080)
    fake_ls._items_in_roi = lambda items, roi: [it for it in items if roi[0] <= it[1][0] + it[1][2] / 2 <= roi[2] and roi[1] <= it[1][1] + it[1][3] / 2 <= roi[3]]
    fake_ls._find_busy_box = lambda items: next((b for t, b in items if "预" not in t and any(k in t for k in ("下载中", "下载", "校验解压"))), None)
    fake_ls._download_progress_texts = lambda items: tuple(re.sub(r"\d{1,}:\d{2}(?::\d{2})*", "", t) for t, _ in items if any(k in t for k in ("%", "MB", "GB", "KB")))
    fake_ls._read_texts = lambda hwnd: lp_frames.pop(0) if len(lp_frames) > 1 else lp_frames[0]
    fake_ls._click_box = lambda hwnd, box, **kw: lp_clicks.append((hwnd, box))
    ns_lp["_install"](fake_ls, clock=lambda: lp_clock[0], disk_free_fn=lambda _p: lp_free[0])

    def start_game_via_launcher(launcher_path, on_log=None, stop_event=None, client_path=None):
        return fake_ls._read_texts(722314)

    got_after_click = start_game_via_launcher("D:/Wuthering Waves/launcher.exe", on_log=lp_logs.append)
    # 进度掉帧帧（无「下载中」，仅 00:43:153.88%）仍应被包裹后的 _find_busy_box 判为忙碌，且带按钮或预下载不误判
    busy_drop_hit = fake_ls._find_busy_box(ocr_busy_drop)
    busy_preload_hit = fake_ls._find_busy_box([("预下载 50%", (1500, 940, 100, 30))])
    busy_with_start = fake_ls._find_busy_box([("进入游戏", (1600, 940, 100, 30)), ("100%", (1500, 1000, 60, 20))])
    # 进度停滞（仍为 ocr_busy_1 的 3.75%）即使过 200s 也不发心跳；进度推进到 11.61% 且满 180s 发一行心跳
    lp_clock[0] = 310.0
    start_game_via_launcher("D:/Wuthering Waves/launcher.exe", on_log=lp_logs.append)  # consumes ocr_busy_drop (3.88% -> 推进心跳 1)
    lp_clock[0] = 520.0
    lp_frames[:] = [ocr_busy_drop, ocr_busy_2]
    start_game_via_launcher("D:/Wuthering Waves/launcher.exe", on_log=lp_logs.append)  # same 3.88% -> 零心跳
    lp_clock[0] = 530.0
    start_game_via_launcher("D:/Wuthering Waves/launcher.exe", on_log=lp_logs.append)  # 11.61% -> 推进心跳 2

    # 磁盘不足全量包时自动先点「精简」再点「开始更新」
    lp_free[0] = int(24.0 * (1024 ** 3))
    lp_clock[0] = 900.0
    lp_frames[:] = [ocr_0948, ocr_busy_1]
    start_game_via_launcher("D:/Wuthering Waves/launcher.exe", on_log=lp_logs.append)

    # #291 回归：update_only=True 解压完成后启动器自启分目录客户端并缩入托盘（连续 3 帧 OCR 0 条）-> 结束未托管客户端并唤醒启动器回「进入游戏」
    lp_killed, lp_restored = [], []
    fake_ls._resolve_install_dir = lambda _lp: Path("D:/Wuthering Waves Game")
    fake_ls.find_client_pids = lambda cp, _lp: {12396} if cp and "Wuthering Waves Game" in str(cp) else set()
    fake_ls._terminate_autolaunched_pids = lambda pids: lp_killed.extend(pids)
    fake_ls.win32gui = types.SimpleNamespace(ShowWindow=lambda h, cmd: lp_restored.append((h, cmd)))
    ocr_ready = [("进入游戏", (1597, 941, 121, 31))]
    lp_frames[:] = [[], [], [], ocr_ready]

    def _run_update_only():
        def start_game_via_launcher(launcher_path, on_log=None, stop_event=None, client_path=None, update_only=True):
            update_went_busy = True  # noqa: F841 - read from caller f_locals
            return [fake_ls._read_texts(722314) for _ in range(3)]
        return start_game_via_launcher(Path("D:/Wuthering Waves/launcher.exe"), on_log=lp_logs.append, update_only=True)

    tray_frames = _run_update_only()

    check("launcher_popup (#290/#291): 4.0 full/lite modal, progress-bar OCR drop, 180s heartbeat & update_only tray recovery", (
        (plan_full["tier"], plan_full["tier_box"], plan_full["confirm_box"], plan_full["full_gb"], plan_full["lite_gb"]),
        (plan_lite["tier"], plan_lite["tier_box"], plan_full["confirm_box"]),
        plan_none,
        got_after_click == ocr_busy_1,
        busy_drop_hit,
        busy_preload_hit,
        busy_with_start,
        lp_clicks,
        [("资源更新确认弹窗（全量 30.34GB）" in m, "推进中" in m, "切换为「精简」" in m) for m in lp_logs[:5]],
        (lp_killed, lp_restored, tray_frames, "缩入托盘" in lp_logs[-1]),
    ), (
        ("全量", None, (1249, 754, 81, 24), 30.34, 16.84),
        ("精简", (990, 510, 55, 30), (1249, 754, 81, 24)),
        None,
        True,
        (1685, 1010, 159, 19),
        None,
        None,
        [(722314, (1249, 754, 81, 24)), (722314, (990, 510, 55, 30)), (722314, (1249, 754, 81, 24))],
        [(True, False, False), (False, True, False), (False, True, False), (False, False, True), (False, False, False)],
        ([12396], [(722314, 9)], [[], [], ocr_ready], True),
    ))


# ------------------------------------------------------------ 9. mastercfg YAML, masuser pick & beta.3 layout

def _part_masconfig_and_users():
    """mastercfg YAML parser/local_time/offline edits, masuser.pick consistency across 4 readers & beta.3 layout."""
    fx = stagegate_fx()
    os.environ.update(SERVERCHAN_KEY="")
    from ark_relay.core import mastercfg as mc, plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import commands, queues, snapshot, stagegate as sg

    doc = mc.loads(r"""order:
- uid: aaa
  type: QueueConfig
- uid: bbb
  type: QueueConfig
data:
  aaa:
    Info: {Name: 早班, TimeEnabled: true, Delay: 0, Ratio: 1.5, ScriptAfterTask: null, Note: ~}
    Pipeline: '{"Data": {"Week": "2026-W42",
      "Notes": "it''s", "Tag": "[{\"text\": \"日常\"}]"},
      "Run": 2}'
    Quoted: "a\tb \u4e2d
      c"
    Long: a plain line
      that folds
    Empty: {}
    None: []
    '2026-10-22': date key
""")
    info, yroot = doc["data"]["aaa"]["Info"], tmpdir()
    write_mas_yaml(
        yroot,
        queues=[mas_queue("q1", {"Name": "早班", "TimeEnabled": True},
                          times=[("t1", {"Enabled": True, "Time": "2000-01-01T01:00:00Z", "Days": _ALL_DAYS})],
                          items=[("i1", {"Info": {"ScriptId": "s1"}, "Schedule": {
                              "Days": _ALL_DAYS, "Enabled": True, "Mode": "fixed_time", "Time": "1999-12-31T16:00:00Z"}})])],
        scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "MAA"}},
                            users=[("u1", {"Info": {"Name": "默认用户"}, "Stage": {"Stage": "CE-6", "MedicineNumb": 0}})]),
                 mas_script("s2", "MaaEndConfig", {"Info": {"Name": "MaaEnd"}, "Game": {"WaitTime": 60}})],
    )
    os.environ["ARK_AUTOMAS_DIR"] = str(yroot)
    with patched(commands, _backend_scripts=lambda: (None, ""), _stage_refusal=lambda s: ""), \
         patched(queues, _enabled_via_backend=lambda n, e: None):
        ed = (commands._set_stage("1-7")[0], commands._set_medicine(5)[0],
              commands._set_wait_time(120)[0], queues.apply(yroot, "早班", enabled=False)[0])
    sb, qb = mc.read(yroot / "config" / "scripts.yaml")["data"], mc.read(yroot / "config" / "queues.yaml")["data"]
    check("YAML loads, iter_nodes, local_time, plan.schedule & offline edits", (
        [x["uid"] for x in doc["order"]], (info["TimeEnabled"], info["Delay"], info["Ratio"], info["ScriptAfterTask"], info["Note"]),
        json.loads(doc["data"]["aaa"]["Pipeline"]), doc["data"]["aaa"]["Quoted"], doc["data"]["aaa"]["Long"],
        doc["data"]["aaa"]["Empty"], doc["data"]["aaa"]["None"], doc["data"]["aaa"]["2026-10-22"],
        mc.loads("a: [1, 2]\n"), mc.loads("a: |\n  text\n"),
        [_raised(mc.loads, b).startswith("ValueError") for b in (":\n  - [broken\n", "a: [1, 2\n")],
        [e["uid"] for e, _ in mc.iter_nodes(mc.read(yroot / "config" / "queues.yaml"))],
        mc.local_time("2000-01-01T01:00:00Z", "Time"), mc.local_time("2026-10-22T01:00:00Z", "LastTimedStart"),
        mc.local_time("1999-12-31T16:00:00Z", "Time"), _raised(mc.read, tmpdir() / "scripts.yaml").startswith("FileNotFoundError"),
        ed, (sb["s1"]["users"]["data"]["u1"]["Stage"]["Stage"], sb["s1"]["users"]["data"]["u1"]["Stage"]["MedicineNumb"],
             sb["s2"]["Game"]["WaitTime"], qb["q1"]["Info"]["TimeEnabled"]),
        (yroot / "config" / "QueueConfig.json").exists() or (yroot / "config" / "ScriptConfig.json").exists(),
    ), (["aaa", "bbb"], (True, 0, 1.5, None, None), {"Data": {"Week": "2026-W42", "Notes": "it's", "Tag": '[{"text": "日常"}]'}, "Run": 2},
        "a\tb 中 c", "a plain line that folds", {}, [], "date key", {"a": [1, 2]}, {"a": "text\n"}, [True, True],
        ["q1"], "09:00", "2026-10-22 09:00", "00:00", True, (True, True, True, True), ("1-7", 5, 120, False), False))

    mk_u = lambda stg, **kw: {"Info": {"Name": stg, **kw}, "Stage": {
        "Stage": stg, "Stage_1": "-", "Stage_2": "-", "Stage_3": "-", "StageMode": "Fixed", "MedicineNumb": 0}, "Task": {"IfFight": True}}  # noqa: E731
    pick_res = []
    for i1, i2 in (({}, {}), ({"Status": False}, {}), ({"RemainedDay": 0}, {}), ({"Status": False}, {"Status": False})):
        u1, u2 = mk_u("1-7", **i1), mk_u("CE-6", **i2)
        users, dp = {"instances": [{"uid": "U1"}, {"uid": "U2"}], "U1": u1, "U2": u2}, tmpdir()
        write_mas_yaml(dp, scripts=[mas_script("S", "MaaConfig", {"Info": {"Name": "MAA", "Path": r"D:\ark\maa"}},
                                               users=[("U1", u1), ("U2", u2)])])
        mfn = lambda p, b=None, timeout=15, _u=users: ({"data": {"S": {"Info": {"Name": "MAA"}}}} if p == "/api/scripts/get" else {"data": _u})  # noqa: E731
        out: dict = {}
        with patched(commands, _mas=mfn), patched(snapshot, _post=mfn):
            uid = commands._find_user("MAA")[1]
            snapshot._mas(out)
        pick_res.append((users[uid]["Stage"]["Stage"], (out.get("MAA") or {}).get("关卡"),
                         snapshot.maa_from_files(dp)["关卡"],
                         next(iter(plan._scripts(dp / "config").values())).get("stage_info", {}).get("Stage")))

    old_u = {"Info": {"Stage": "YW-4", "MedicineNumb": 3, "Annihilation": "Close"}, "Task": {}}
    new_u = {"Info": {"Name": "x"}, "Stage": {"Stage": "YW-4", "MedicineNumb": 3}, "Task": {"Annihilation": "Close"}}
    sat9, morning, d_b3 = datetime(2026, 10, 10, 9, 0, tzinfo=SERVER_TZ), fx.maa_dir(tmpdir()), fx.automas_dir(tmpdir(), beta3=True)
    maa_p = next(s for s in plan._scripts(d_b3 / "config").values() if s.get("kind") == "MAA")
    snap_b3 = snapshot.maa_from_files(d_b3)
    sent_w, live_u = [], json.loads(json.dumps(new_u))
    def fake_w(r, pl):
        if r.endswith("/update"):
            sent_w.append(pl["data"])
            for g_, kv in pl["data"].items():
                live_u.setdefault(g_, {}).update(kv)
            return {"code": 200}
        return {"data": {"U": live_u}}
    with patched(commands, _find_user=lambda s: ("S", "U", live_u), _mas=fake_w):
        w_res = commands._user_item_via_api("MAA", "Info.MedicineNumb", 5)
    check("masuser.pick consistency & beta.3 moved keys", (
        pick_res, mc.pick({}), mc.pick({"instances": [{"uid": "U1"}]}), mc.pick({"instances": [], "U9": {"Info": {}}})[0],
        (mc.get(new_u, "Stage"), mc.get(new_u, "MedicineNumb"), mc.get(new_u, "Annihilation"), mc.info_view(new_u).get("Stage")),
        (mc.get(old_u, "Stage"), mc.get(old_u, "MedicineNumb"), mc.get(old_u, "Annihilation"), mc.info_view(old_u).get("Stage")),
        (mc.resolve(old_u, "Info.MedicineNumb"), mc.resolve(new_u, "Info.Annihilation"), mc.resolve(new_u, "Task.IfFight")),
        sg.run_verdict(d_b3, morning, sat9)[:2], sg.run_verdict(fx.automas_dir(tmpdir()), morning, sat9)[:2],
        (maa_p.get("stage_mode"), (maa_p.get("stage_info") or {}).get("Stage"), maa_p.get("annihilation")),
        (snap_b3.get("关卡"), snap_b3.get("理智药"), snap_b3.get("剿灭")), w_res, sent_w,
    ), ([("1-7",) * 4, ("CE-6",) * 4, ("CE-6",) * 4, ("1-7",) * 4], None, None, "U9",
        ("YW-4", 3, "Close", "YW-4"), (None, None, None, None), ("Stage.MedicineNumb", "Task.Annihilation", "Task.IfFight"),
        (sg.NO, "YW-4"), (sg.NO, "YW-4"), ("Fixed", "YW-4", "Annihilation"), ("YW-4", 0, "Annihilation"), ("", 3, 5), [{"Stage": {"MedicineNumb": 5}}]))


# ------------------------------------------------------------ 10. mastercfg contract, v5.8 sanity split & phone labels

def _part_mascontract_and_v58():
    """mastercfg CONTRACT, version-gated & v5.8 sanity-split checks, selfcheck/report_contract, phone labels & snapshot."""
    fx = stagegate_fx()
    os.environ.update(SERVERCHAN_KEY="")
    from ark_relay.core import mastercfg as mc, texts
    from ark_relay.features import commands, phone, selfcheck, snapshot

    def edit_s(root: Path, fn) -> Path:
        f = root / "config" / "scripts.yaml"
        data = mc.read(f)
        fn(data["data"])
        f.write_text(dump_yaml(data), encoding="utf-8")
        return root

    drop_st = lambda d: (d["S-MAA"]["users"]["data"]["U1"]["Stage"].pop("Stage"), d["S-MAA"]["users"]["data"]["U1"]["Info"].pop("Stage", None))  # noqa: E731
    WKEYS, items = ("SetResolution", "CloseOnFinish", "RestoreDisplayType", "RestoreResolution"), mc.CONTRACT
    b3, v58_dir = fx.automas_dir(tmpdir(), beta3=True), _make_v58_dir()
    cases = [
        (b3, "", []),
        (edit_s(fx.automas_dir(tmpdir(), beta3=True), lambda d: [
            d["S-MAA"]["users"]["data"]["U1"]["Info"].__setitem__(k, d["S-MAA"]["users"]["data"]["U1"][g].pop(k))
            for k, g in mc.MOVED.items() if k in (d["S-MAA"]["users"]["data"]["U1"].get(g) or {})]), "",
         [("MAA", p) for p in ("Stage.MedicineNumb", "Stage.SeriesNumb", "Stage.Stage", "Stage.StageMode",
                               "Stage.Stage_1", "Stage.Stage_2", "Stage.Stage_3", "Task.Annihilation")]),
        (edit_s(fx.automas_dir(tmpdir(), beta3=True), drop_st), "", [("MAA", "Stage.Stage")]),
        (b3, "v5.7.0-beta.4", [("MaaEnd", "Game.LaunchMode"), ("MaaEnd", "Game.LauncherPath")]),
        (b3, "v5.7.0-beta.3", []),
        (edit_s(fx.automas_dir(tmpdir(), beta3=True), lambda d: d["S-END"]["Game"].update(LaunchMode="Launcher", LauncherPath="")), "v5.7.0-beta.4", []),
        (edit_s(fx.automas_dir(tmpdir(), beta3=True), lambda d: d["S-END"]["Game"].pop("Path")), "", [("MaaEnd", "Game.Path")]),
        (edit_s(fx.automas_dir(tmpdir(), beta3=True), lambda d: [d["S-END"]["Game"].pop(k) for k in (*WKEYS, "ControllerType")]), "",
         sorted([("MaaEnd", f"Game.{k}") for k in (*WKEYS, "ControllerType")])),
        (v58_dir, "v5.8.0", []), (v58_dir, "", []),
        (_make_v58_dir("IfProtocolSpace"), "v5.8.0", [("MaaEnd", "Task.IfProtocolSpace")]),
        (_make_v58_dir("IfAutoEssence"), "v5.8.0", [("MaaEnd", "Task.IfAutoEssence")]),
        (_make_v58_dir("IfProtocolSpace", "IfAutoEssence"), "v5.8.0", [("MaaEnd", "Task.IfAutoEssence"), ("MaaEnd", "Task.IfProtocolSpace")]),
        (_make_v58_dir("IfAutoEssence", if_sanity=True), "v5.8.0", [("MaaEnd", "Task.IfAutoEssence")]),
        (_make_v58_dir("IfProtocolSpace", "IfAutoEssence", if_sanity=True), "v5.7.0-beta.4",
         [("MaaEnd", "Task.IfAutoEssence"), ("MaaEnd", "Task.IfProtocolSpace")]),
    ]
    st_lns = texts.mas_contract_lines(mc.check(edit_s(fx.automas_dir(tmpdir(), beta3=True), drop_st)).missing)
    ps_lns = texts.mas_contract_lines(mc.check(_make_v58_dir("IfProtocolSpace"), "v5.8.0").missing)
    check("CONTRACT metadata, version_key & all 15 mastercfg.check variants", (
        {("Stage", k) for k in ("Stage", "StageMode", "MedicineNumb")} <= {(i.group, i.key) for i in items},
        [i.path for i in items if not i.source or i.use not in texts.MAS_SETTING_WHAT or i.use not in texts.MAS_SETTING_BREAKS],
        {i.kind for i in items}, {(i.kind, i.path) for i in items if i.use == "maaend_launch"},
        [(i.kind, i.path, i.since) for i in items if i.use == "maaend_window"],
        mc.version_key("v5.7.0-beta.3") < mc.version_key("v5.7.0-beta.4") < mc.version_key("v5.7.0") < mc.version_key("v5.7.1-beta.1"),
        mc.version_key("nonsense"),
        [(sorted((i.kind, i.path) for i in mc.check(r_, v).missing), mc.check(r_, v).unreadable) for r_, v, _ in cases],
        st_lns, [p for x in st_lns + ps_lns for p in texts.plain(x)], any("终末地的理智用途和基质设置" in ln for ln in ps_lns),
    ), (True, [], {"MAA", "MaaEnd", "OK-WW", "queue", "plan"},
        {("MaaEnd", f"Game.{k}") for k in ("Path", "LaunchMode", "LauncherPath", "ControllerType")},
        [("MaaEnd", f"Game.{k}", "") for k in WKEYS], True, None, [(sorted(w), []) for _, _, w in cases],
        ["中继读不到方舟的关卡设置（关卡一栏里找不到），开跑前查关卡、明日安排、手机上显示和修改关卡都不对了"], [], True))

    SELF_G = dict(procs=lambda: [(1, r"D:\ark\automas\repo\main.py")], mas_up=lambda: True,
                  schedule=lambda: [{"name": "早班", "times": ["09:00"]}], channels=lambda: ["群"],
                  run_ok=lambda c: (True, ""), has_module=lambda m: True, virt=lambda: "VBS=0 HV=False")
    os.environ["ARK_LOG_FILE"] = str(tmpdir() / "log" / "relay.log")

    def sc_chk(rd, lv=None):
        (Path(rd) / "state").mkdir(exist_ok=True)
        cfg_ = types.SimpleNamespace(automas_dir=str(rd), state_dir=Path(rd) / "state", history_dir=str(rd), phone_topic="t", phone_pin="1")
        extra = {"_live_automas_version": lambda: lv} if lv else {}
        with patched(commands, _mas=lambda *a, **k: {"data": {}}), patched(selfcheck, _handed_updates_gaps=lambda s: [], **extra):
            return [c for c in selfcheck.run(cfg_, **SELF_G) if c.name == texts.MAS_CONTRACT_CHECK]

    b_b3 = sc_chk(edit_s(fx.automas_dir(tmpdir(), beta3=True), drop_st))
    b_v58 = selfcheck.contract_check(types.SimpleNamespace(automas_dir=str(_make_v58_dir("IfAutoEssence"))))
    n1, n2, n3, n4, lg_r = _Notifier(), _Notifier(), _Notifier(), _Notifier(), _WarnLog()
    c1 = selfcheck.report_contract(types.SimpleNamespace(automas_dir=str(edit_s(fx.automas_dir(tmpdir(), beta3=True), drop_st))), n1, "v5.7.0-beta.3")
    selfcheck.report_contract(types.SimpleNamespace(automas_dir=str(b3)), n2, "v5.7.0-beta.3")
    selfcheck.report_contract(types.SimpleNamespace(automas_dir=str(b3)), n3, "v5.7.0-beta.4")
    c4 = selfcheck.report_contract(types.SimpleNamespace(automas_dir=str(v58_dir)), n4, "v5.8.0")
    c5 = selfcheck.report_contract(types.SimpleNamespace(automas_dir=str(tmpdir())), _Notifier(), "v5.7.0-beta.3", lg_r)
    check("selfcheck & report_contract", (
        [c.ok for c in sc_chk(b3)], [c.ok for c in b_b3], "方舟的关卡设置" in b_b3[0].detail, [c.ok for c in sc_chk(tmpdir())],
        [(c.ok, c.detail) for c in sc_chk(v58_dir, "v5.8.0")], (b_v58.ok, "终末地的理智用途和基质设置" in b_v58.detail),
        (c1.ok, [(t, a) for t, _, a in n1.sent], "v5.7.0-beta.3" in n1.sent[0][1] and "方舟的关卡设置" in n1.sent[0][1]
         and not texts.plain(texts.AUTOMAS_CONTRACT + n1.sent[0][1])),
        n2.sent, bool(n3.sent) and "终末地的游戏位置和开游戏方式" in n3.sent[0][1] and not texts.plain(n3.sent[0][1]),
        (c4.ok, n4.sent), (c5.ok, len(lg_r.warned)),
    ), ([True], [False], True, [None], [(True, "")], (False, True),
        (False, [(texts.AUTOMAS_CONTRACT, True)], True), [], True, (True, []), (None, 1)))

    pkg_r = _write_files(tmpdir("v58-pyd-"), {
        "app/models/config/shared.py": _PYD_SHARED,
        "app/models/config/script.py": _PYD_MAA + "\nfrom .shared import AccountRunStatusFields, OkwwTaskFields\n" + _PYD_REST,
    })
    v510_r = _write_files(tmpdir("v510-pyd-"), {
        "app/models/config.py": 'class MaaEndUserConfig:\n    def __init__(self):\n        ## 过期\n        self.Task_SanityTaskType = ConfigItem("Task", "SanityTaskType", "x")\n',
        "repo/app/models/config/shared.py": _PYD_SHARED,
        "repo/app/models/config/script.py": "from typing import Annotated, Literal\nfrom pydantic import Field\nfrom .shared import AccountNameFields, AccountRunStatusFields, OkwwTaskFields\n" + _PYD_REST,
        "plugins/pypi/site-packages/maa_adapter/config/user.py": _PYD_MAA,
    })
    rl = phone._mas_labels(pkg_r)
    ol = phone._options(types.SimpleNamespace(automas_dir=pkg_r)).get("_labels") or {}
    vl = phone._mas_labels(v510_r)
    live_u = {"Info": {"Name": "endfield", "IfQuickConfig": True}, "Task": {
        "IfProtocolSpace": False, "IfAutoEssence": True, "IfAutoUseSpMedication": True,
        "SanityTaskType": "OperatorProgression", "AutoEssenceSpecifiedLocation": "VFTheHub",
    }}

    def fmas(p, b=None, timeout=15):
        if p == "/api/scripts/get":
            return {"data": {"s-end": {"Info": {"Name": "MaaEnd", "Path": r"D:\ark\maaend"}}}}
        if p == "/api/scripts/user/get":
            return {"data": {"u-end": live_u}}
        for g_, kv in (b.get("data") or {}).items():
            live_u.setdefault(g_, {}).update(kv)
        return {"code": 200, "status": "success"}

    with patched(commands, _mas=fmas), patched(snapshot, _post=fmas):
        s_on, s_off, s_v57 = {}, {}, {}
        snapshot._mas(s_on)
        sc_ok = tuple(commands._set_config({"script": "MaaEnd", "path": p, "value": v})[0]
                      for p, v in (("Task.IfProtocolSpace", True), ("Task.IfAutoEssence", False),
                                   ("Task.AutoEssenceSpecifiedLocation", "WLQingboStockade")))
        ok_old, msg_old = commands._set_config({"script": "MaaEnd", "path": "Task.IfSanity", "value": False})
        live_u["Task"].update(IfProtocolSpace=False, IfAutoEssence=False)
        snapshot._mas(s_off)
        live_u["Task"] = {"IfSanity": True, "IfAutoUseSpMedication": False, "SanityTaskType": "ProtocolSpace", "AutoEssenceSpecifiedLocation": ""}
        snapshot._mas(s_v57)

    _write_files(v58_dir, {"data/s-end/Default/ConfigFile/mxu-MaaEnd.json": json.dumps({
        "instances": [{"id": "automas", "name": "AUTO-MAS", "controllerName": "Win32",
                       "tasks": [{"taskName": n, "enabled": on, "enabledByController": {"Win32": on}, "optionValues": {}}
                                 for n, on in (("ProtocolSpace", True), ("AutoEssence", False))]}]
    })})
    os.environ["ARK_STATE_DIR"] = str(v58_dir / "state")
    w1, w2 = mc.write_maaend(v58_dir, None, "AutoEssence/@enabled", True)[0], mc.write_maaend(v58_dir, None, "ProtocolSpace/@enabled", False)[0]
    df = json.loads((v58_dir / "data/s-end/Default/ConfigFile/mxu-MaaEnd.json").read_text(encoding="utf-8"))
    check("phone labels/SHOWN, v5.10 shadowing, snapshot/set_config & write_maaend", (
        all(k in phone.SHOWN for k in ("Task.IfProtocolSpace", "Task.IfAutoEssence")), "Task.IfSanity" in phone.SHOWN,
        phone.receipt_target({"action": "set_config", "script": "MaaEnd", "path": "Task.IfProtocolSpace"}),
        phone.receipt_target({"action": "set_config", "script": "MaaEnd", "path": "Task.IfAutoEssence"}),
        rl["MaaEnd"]["Task.IfProtocolSpace"]["label"], rl["MaaEnd"]["Task.IfAutoEssence"]["label"], rl["MaaEnd"]["Task.SanityTaskType"],
        rl["MaaEnd"]["Data.LastProxyStatus"]["options"][:2], rl["MAA"]["Stage.Stage"]["label"], rl["MAA"]["Task.Annihilation"]["options"][:2],
        rl["OK-WW"]["Task.WhichToFarm"]["options"], rl["OK-WW"]["Task.AdditionalTasks"]["options"],
        ol.get("MaaEnd|Task.IfProtocolSpace"), ol.get("MAA|Stage.SeriesNumb"), ol.get("OK-WW|Task.MaterialSelection"),
        (vl["MAA"]["Stage.Stage"]["label"], vl["MaaEnd"]["Task.SanityTaskType"]["label"], vl["OK-WW"]["Task.WhichToFarm"]["label"]),
        tuple(s_on["MaaEnd"][k] for k in ("开理智", "协议空间", "自动刷基质", "自动吃药", "理智任务", "基质地点")),
        sc_ok, (ok_old, "没有 Task.IfSanity" in msg_old),
        tuple(s_off["MaaEnd"][k] for k in ("开理智", "协议空间", "自动刷基质")),
        tuple(s_v57["MaaEnd"][k] for k in ("开理智", "协议空间", "自动刷基质")),
        hasattr(mc, "guard_maaend_protocol_space"), w1, w2,
        mc._maaend_task(df, "ProtocolSpace")["enabled"], mc._maaend_task(df, "AutoEssence")["enabled"],
    ), (True, False, "MaaEnd:Task.IfProtocolSpace", "MaaEnd:Task.IfAutoEssence", "协议空间（库存保持）", "基质刷取",
        {"label": "理智任务类型", "options": ["OperatorProgression", "WeaponProgression", "CrisisDrills", "Essence"]},
        ["未知", "成功"], "主关卡", ["Close", "Annihilation"], ["Tacet Suppression", "Forgery Challenge", "Simulation Challenge"],
        ["Check Weekly Garden", "Auto Farm all Nightmare Nest"], "协议空间（库存保持）", "连战次数", "模拟领域材料",
        ("主关卡", "理智任务类型", "每日任务体力用途（日常任务按账号覆写或绑定计划生效）"),
        (True, False, True, True, "OperatorProgression", "VFTheHub"), (True, True, True), (False, True),
        (False, False, False), (None, None, None), False, True, True, False, True))

    # v5.10.0-beta.4 full snake_case adapter schema (scripts.yaml, plans.yaml, /api/scripts/*, selfcheck, queues, commands, snapshot)
    from ark_relay.core import plan as _plan_mod
    from ark_relay.core.config import SERVER_TZ as _SRV_TZ
    from ark_relay.features import annihilation as _anni_mod, queues as _queues_mod
    b4 = tmpdir("v510b4-snake-")
    write_mas_yaml(
        b4,
        scripts={
            "order": [
                {"uid": "s-maa", "type": "MaaConfig"},
                {"uid": "s-end", "type": "MaaEndConfig"},
                {"uid": "s-ww", "type": "OkwwConfig"},
            ],
            "data": {
                "s-maa": {
                    "info": {"name": "MAA", "path": r"D:\ark\maa"},
                    "run": {"if_check_game_update": True, "if_auto_install_game_apk": True},
                    "users": {
                        "order": [{"uid": "u-maa", "type": "MaaUserConfig"}],
                        "data": {
                            "u-maa": {
                                "info": {"name": "arknights", "enabled": True, "remained_day": -1, "if_quick_config": True},
                                "stage": {"stage_mode": "Fixed", "stage": "PR-D-1", "stage_1": "-", "stage_2": "-", "stage_3": "-", "medicine_numb": 1, "series_numb": "1"},
                                "task": {"if_fight": True, "annihilation": "Annihilation", "if_activity_first": False, "activity_stage_index": 1},
                                "data": {"annihilation_completed_week": "2026-W52"},
                            }
                        },
                    },
                },
                "s-end": {
                    "info": {"name": "MaaEnd", "path": r"D:\ark\maaend"},
                    "game": {"game_id": "g-end", "unavailable_reason": ""},
                    "game_settings": {"controller_type": "Win32-Front", "wait_time": 60, "set_resolution": True},
                    "run": {"run_times_limit": 1},
                    "program_update": {"takeover_enabled": True, "channel": "beta"},
                    "users": {
                        "order": [{"uid": "u-end", "type": "MaaEndUserConfig"}],
                        "data": {
                            "u-end": {
                                "info": {"name": "endfield", "enabled": True, "remained_day": -1, "if_quick_config": False},
                                "task": {
                                    "if_protocol_space": False, "if_auto_essence": True,
                                    "if_auto_use_sp_medication": True, "sanity_task_type": "OperatorProgression",
                                    "operator_progression": "OperatorEXP", "auto_essence_specified_location": "VFTheHub",
                                },
                            }
                        },
                    },
                },
                "s-ww": {
                    "info": {"name": "OK-WW", "root_path": r"D:\ark\okww"},
                    "game_options": {"enabled": True, "path": r"D:\Wuthering Waves\launcher.exe", "if_auto_update": True},
                    "users": {
                        "order": [{"uid": "u-ww", "type": "OkwwUserConfig"}],
                        "data": {
                            "u-ww": {
                                "info": {"name": "wuwa", "enabled": True, "remained_day": -1, "if_quick_config": True},
                                "task": {
                                    "which_to_farm": "Simulation Challenge",
                                    "which_tacet_suppression_to_farm": 1,
                                    "which_forgery_challenge_to_farm": 1,
                                    "material_selection": "Shell Credit",
                                    "farm_nightmare_nest_for_daily_echo": True,
                                    "additional_tasks": [],
                                },
                            }
                        },
                    },
                },
            },
        },
        plans={
            "order": [{"uid": "p-1", "type": "MaaPlanConfig"}],
            "data": {"p-1": {"info": {"name": "主计划", "mode": "ALL"}, "all": {"stage": "1-7", "stage_1": "-", "stage_2": "-", "stage_3": "-", "medicine_numb": 0}}},
        },
        queues={
            "order": [{"uid": "q-1", "type": "QueueConfig"}],
            "data": {
                "q-1": {
                    "Info": {"Name": "早班", "TimeEnabled": True, "CycleEnabled": False, "AfterAccomplish": "NoAction", "StartUpMode": "Never"},
                    "TimeSet": {"order": [{"uid": "t-1", "type": "TimeSet"}], "data": {"t-1": {"Info": {"Enabled": True, "Time": "2000-01-01T01:00:00Z", "Days": ["Monday"]}}}},
                    "QueueItem": {"order": [{"uid": "qi-1", "type": "QueueItem"}], "data": {"qi-1": {"Info": {"ScriptId": "s-maa"}, "Schedule": {"Days": ["Monday"]}}}},
                }
            },
        },
    )
    b4_scripts_api = mc.read(b4 / "config" / mc.SCRIPTS)["data"]
    b4_users_api = {sid: sc["users"]["data"] for sid, sc in b4_scripts_api.items()}
    b4_updates: list[tuple[str, dict]] = []

    def b4_mas(path, body=None, timeout=15):
        if path == "/api/scripts/get":
            return {"code": 200, "data": {sid: {k: v for k, v in sc.items() if k != "users"} for sid, sc in b4_scripts_api.items()}}
        if path == "/api/scripts/user/get":
            return {"code": 200, "data": b4_users_api[body["scriptId"]]}
        if path == "/api/scripts/user/update":
            b4_updates.append((path, body["data"]))
            u = b4_users_api[body["scriptId"]][body["userId"]]
            for g_, kv in body["data"].items():
                u[g_].update(kv)
            return {"code": 200, "status": "success"}
        if path == "/api/scripts/update":
            b4_updates.append((path, body["data"]))
            sc = b4_scripts_api[body["scriptId"]]
            for g_, kv in body["data"].items():
                sc[g_].update(kv)
            return {"code": 200, "status": "success"}
        return {"code": 200, "data": {}}

    b4_chk = mc.check(b4, "v5.10.0-beta.4")
    b4_plan_sc = _plan_mod._scripts(b4 / "config")
    b4_quick = _plan_mod._okww_quick_overrides(b4)
    b4_mf = snapshot.maa_from_files(b4)
    b4_snap: dict = {}
    with patched(commands, _mas=b4_mas), patched(snapshot, _post=b4_mas), patched(selfcheck, _is_file=lambda p: True):
        b4_handed = selfcheck._handed_updates_gaps(b4_mas("/api/scripts/get")["data"])
        b4_preupd = mc.check_maaend_preupdate(b4, b4_mas("/api/scripts/get")["data"])
        snapshot._mas(b4_snap)
        _, b4_lim, b4_lim_why = _queues_mod._read("MaaEnd")
        b4_u_ok, _ = commands._user_item_report("MAA", "Stage.MedicineNumb", 5)
        b4_s_ok, _ = commands._script_item_via_api(b4_mas("/api/scripts/get"), "MaaEnd", "Run.RunTimesLimit", 2)
        b4_anni = _anni_mod.WeeklyGate(b4 / "state", b4)._status(datetime(2026, 12, 26, 12, 0, tzinfo=_SRV_TZ))
    check("v5.10.0-beta.4 snake_case contract, selfcheck, plan, snapshot, queues, annihilation & API writes", (
        (b4_chk.missing, b4_chk.unreadable, b4_chk.judged > 0),
        b4_handed,
        b4_preupd,
        (b4_plan_sc["s-maa"]["name"], b4_plan_sc["s-maa"]["stage_info"]["Stage"], b4_plan_sc["s-end"]["name"], b4_plan_sc["s-ww"]["path"]),
        b4_quick.get("Material Selection"),
        (b4_mf["关卡"], b4_mf["作战开关"], b4_snap["MAA"]["关卡"], b4_snap["MaaEnd"]["详细"], b4_snap["OK-WW(MAS侧)"]["WhichToFarm"]),
        (b4_lim, b4_lim_why),
        (b4_u_ok, b4_s_ok, b4_updates),
        b4_anni,
    ), (
        ([], [], True),
        [],
        [],
        ("MAA", "PR-D-1", "MaaEnd", r"D:\ark\okww"),
        "Shell Credit",
        ("PR-D-1", True, "PR-D-1", "OperatorEXP", "Simulation Challenge"),
        (1, ""),
        (True, True, [("/api/scripts/user/update", {"stage": {"medicine_numb": 5}}), ("/api/scripts/update", {"run": {"run_times_limit": 2}})]),
        (True, "Annihilation"),
    ))


# ------------------------------------------------------------ 11. automas_contract_watch CLI & upstream pre-check

def _part_automas_contract_watch():
    """scripts/mac/lib/automas_contract_watch.py: Pydantic/legacy parsing, CNB+TUNA pre-check, local dir & API routes."""
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "mac" / "lib"))
    import automas_contract_watch as w
    from ark_relay.core import mastercfg as mc

    OLD_CI = fx_dir(HERE, "fixtures") / "automas-models" / "config-v5.7.0-beta.4-excerpt.py.txt"
    NEW_B4 = ["MaaEndConfig Game.LaunchMode", "MaaEndConfig Game.LauncherPath"]
    NEW_V58 = ["MaaEndConfig Update.Channel", "MaaEndConfig Update.TakeoverEnabled"]
    named = lambda gaps: sorted(g.split(":")[0] for g in gaps)  # noqa: E731

    def run_main(*argv):
        saved, buf = os.environ.pop("ARK_AUTOMAS_DIR", None), io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = w.main(list(argv))
        finally:
            if saved is not None:
                os.environ["ARK_AUTOMAS_DIR"] = saved
        return code, buf.getvalue()

    def gen_model(items, legacy=None):
        by: dict = {}
        for it in items:
            by.setdefault(it.owner, {}).setdefault(it.group, {})[it.key] = None
        out = ["from typing import Annotated", "from pydantic import Field"]
        for ow, grps in by.items():
            out.append(f"class {ow}(DomainEntry):")
            for grp, keys in grps.items():
                out.append(f"    class {grp}Fields(ConfigGroup):")
                for k in keys:
                    lg = (legacy or {}).get((ow, grp, k))
                    ann = f"Annotated[str, legacy(group={lg[0]!r}, name={lg[1]!r})]" if lg else "str"
                    out.append(f'        {k}: {ann} = Field(default="")')
                out.append(f"    {grp}: {grp}Fields = Field(default_factory={grp}Fields)")
        return "\n".join(out) + "\n"

    def mk_r(pf, rts, inc=()):
        lines = [f"router = APIRouter(prefix={pf!r})" if pf else "router = APIRouter()"]
        lines += [f"router.include_router({i}.router)" for i in inc]
        lines += [f"@router.{m}({p!r})\ndef f{i}(): pass" for i, (m, p) in enumerate(rts)]
        return "\n".join(lines) + "\n"

    api_tree = {
        "app/api/core.py": mk_r("/api/core", [("get", "/health"), ("post", "/close")]),
        "app/api/dispatch.py": mk_r("/api/dispatch", [("get", "/runtime-snapshot"), ("post", "/start"), ("post", "/stop")]),
        "app/api/queue.py": mk_r("/api/queue", [("post", "/get"), ("post", "/update")]),
        "app/api/setting.py": mk_r("/api/setting", [("post", "/get")]),
        "app/api/update.py": mk_r("/api/update", [("post", "/precheck")]),
        "app/api/scripts/__init__.py": mk_r("/api/scripts", [], ("management", "users")),
        "app/api/scripts/management.py": mk_r("", [("post", "/get"), ("post", "/update")]),
        "app/api/scripts/users.py": mk_r("", [("post", "/user/get"), ("post", "/user/update")]),
    }
    broken_tree = {**api_tree, "app/api/update.py": mk_r("/api/update", []), "app/api/core.py": mk_r("/api/core", [("get", "/health")])}

    CONTRACT, MOVED = mc.CONTRACT, mc.MOVED
    mv_from = {(i.owner, i.group, i.key): ("Info", i.key) for i in CONTRACT if i.owner == "MaaUserConfig" and i.key in MOVED}
    full, no_since = w.parse(gen_model(CONTRACT, mv_from)), w.parse(gen_model([i for i in CONTRACT if not i.since], mv_from))
    before = tuple(mc.Item(i.kind, i.level, "Info", i.key, i.use, i.source, i.since)
                   if i.owner == "MaaUserConfig" and i.key in MOVED else i for i in CONTRACT)
    g_mv = w.compare(full, before, version="v5.10.0")
    mv_str = sorted(g.split(":")[0] + " -> " + g.split("moved to ")[1].split(" (")[0] for g in g_mv if "moved to" in g)
    drop_o = w.compare({k: v for k, v in full.items() if k != "MaaPlanConfig"},
                       [mc.Item("MAA", "user", "Stage", "NoSuchKey", "stage", "x:f"), mc.Item("plan", "plan", "Info", "Mode", "plan_table", "x:f")])
    pyd = w.parse({"shared.py": _PYD_SHARED, "script.py": _PYD_MAA + "\n" + _PYD_REST})
    end_it = [i for i in CONTRACT if i.owner == "MaaEndUserConfig"]
    b_end = {("Task", "IfAutoUseSpMedication"): None, ("Task", "SanityTaskType"): None, ("Task", "AutoEssenceSpecifiedLocation"): None}
    c_old, t_old = run_main("--file", str(OLD_CI))

    core_src = gen_model([i for i in CONTRACT if i.owner not in w.ADAPTER_REPOS])
    adp_src = gen_model([i for i in CONTRACT if i.owner in w.ADAPTER_REPOS], mv_from)
    TAG, seen_u, whl_u, raw = "v5.10.1", [], [], "/-/git/raw/v5.10.1/"

    def fhttp(url: str, accept: str = "application/json") -> str:
        seen_u.append(url)
        if url.endswith("/-/releases"):
            return json.dumps([{"tag_name": "v5.10.0", "published_at": "2026-11-20T00:00:00Z", "is_draft": False},
                               {"tag_name": TAG, "published_at": "2026-12-01T00:00:00Z", "is_draft": False}])
        if url.endswith(f"/-/tree/{TAG}/app/models/config"):
            return f'<a href="/x/-/blob/{TAG}/app/models/config/core.py">c</a><a href="/x/-/blob/{TAG}/app/models/config/plugin.py">p</a>'
        if url.endswith(raw + "app/models/config/core.py"):
            return core_src
        if url.endswith(raw + "app/models/config/plugin.py"):
            return "class PluginConfig:\n    pass\n"
        if url.endswith("/simple/auto-mas-maa-adapter/"):
            return '<a href="../../packages/auto_mas_maa_adapter-0.1.6-py3-none-any.whl">o</a><a href="../../packages/auto_mas_maa_adapter-0.1.7-py3-none-any.whl">n</a>'
        for rel, txt in api_tree.items():
            if url.endswith(raw + rel):
                return txt
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)

    wbuf = io.BytesIO()
    with zipfile.ZipFile(wbuf, "w") as zf:
        zf.writestr("maa_adapter/config/__init__.py", "")
        zf.writestr("maa_adapter/config/user.py", adp_src)
    with patched(w, _http=fhttp, _http_bytes=lambda u: whl_u.append(u.rsplit("/", 1)[-1]) or wbuf.getvalue()):
        cfg_f = w.fetch_config(TAG)
        merged = w._fetch_plugin_adapters(cfg_f, w.parse(cfg_f), CONTRACT)
        w1_whl = list(whl_u)
        seen_u.clear()
        c_up, t_up = run_main()
        c_tag = w.newest_tag()
    with patched(w, _http=lambda _u, accept="application/json": (_ for _ in ()).throw(urllib.error.URLError("offline"))):
        c_off, t_off = run_main()
    loc = _write_files(tmpdir("cw-loc-"), {"res/version.json": '{"version": "5.10.0"}', "app/models/config/core.py": core_src,
                                           "plugins/pypi/site-packages/maa_adapter/config/user.py": adp_src, **api_tree})
    loc2 = _write_files(tmpdir("cw-api-"), {"app/models/config/core.py": core_src,
                                            "plugins/pypi/site-packages/maa_adapter/config/user.py": adp_src, **broken_tree})
    c_l, t_l = run_main("--dir", str(loc))
    with patched(mc, CONTRACT=before):
        c_mv, t_mv = run_main("--dir", str(loc))
    ceps, veps = w._relay_endpoints()
    r_ok = w.parse_api_routes(api_tree)
    ep_g = w.compare_endpoints(w.parse_api_routes(broken_tree), ceps, v510_update=veps)
    c_ep, t_ep = run_main("--file", str(loc2), "--tag", "v5.10.0")
    check("contract_watch parse/compare, CNB+TUNA pre-check, local dir & API routes", (
        w.compare(full, CONTRACT, version="v5.10.0"), w.compare(full, CONTRACT), sorted(f"{i.owner} {i.path}" for i in CONTRACT if i.since),
        w.compare(no_since, CONTRACT, version="v5.7.0-beta.3"), named(w.compare(no_since, CONTRACT, version="v5.7.0-beta.4")),
        named(w.compare(no_since, CONTRACT, version="v5.8.0")), named(w.compare(no_since, CONTRACT)), len(g_mv) == len(mv_str) and mv_str,
        any(g.startswith("MaaUserConfig Stage.NoSuchKey: no longer defined") for g in drop_o),
        any(g.startswith("MaaPlanConfig Info.Mode: class MaaPlanConfig is gone") for g in drop_o),
        ("Task", "WhichToFarm") in pyd["OkwwUserConfig"] and ("Info", "Status") in pyd["OkwwUserConfig"],
        pyd["MaaUserConfig"][("Stage", "Stage")], w.compare(pyd, end_it, version="v5.10.0"),
        named(w.compare({"MaaEndUserConfig": {("Task", "IfSanity"): None, **b_end}}, end_it, version="v5.10.0")),
        named(w.compare({"MaaEndUserConfig": {("Task", "IfProtocolSpace"): ("Task", "IfSanity"), **b_end}}, end_it, version="v5.10.0")),
        w.parse(OLD_CI.read_text(encoding="utf-8")), c_old, "未解析到配置模型类" in t_old,
        "cnb.cool" in w.CNB_BASE and "tuna.tsinghua.edu.cn" in w.PYPI_SIMPLE_BASE and not hasattr(w, "_gh"),
        c_tag, sorted(k.rsplit("/", 1)[-1] for k in cfg_f), "MaaUserConfig" in w.parse(cfg_f), "MaaUserConfig" in w.parse(merged),
        w1_whl, c_up, TAG in t_up and "API endpoints" in t_up, [u for u in seen_u if "github" in u],
        c_off, "CNB 上游源读取失败" in t_off, w.detect_local_version(loc), c_l, "v5.10.0" in t_l and "API endpoints" in t_l,
        c_mv, "Info.Stage: moved to Stage.Stage" in t_mv,
        "/api/scripts/user/update" in r_ok and "/api/update/precheck" in r_ok, w.compare_endpoints(r_ok, ceps, v510_update=veps),
        any("/api/core/close" in g for g in ep_g) and any("/api/update/precheck" in g for g in ep_g),
        c_ep, "/api/update/precheck" in t_ep and "/api/core/close" in t_ep,
    ), ([], [], sorted(NEW_B4 + NEW_V58), [], NEW_B4, sorted(NEW_B4 + NEW_V58), sorted(NEW_B4 + NEW_V58),
        [f"MaaUserConfig Info.{k} -> {g}.{k}" for k, g in sorted(MOVED.items())
         if k in {"Annihilation", "MedicineNumb", "SeriesNumb", "Stage", "StageMode", "Stage_1", "Stage_2", "Stage_3"}],
        True, True, True, ("Info", "Stage"), [],
        ["MaaEndUserConfig Task.IfAutoEssence", "MaaEndUserConfig Task.IfProtocolSpace"],
        ["MaaEndUserConfig Task.IfAutoEssence"], {}, 3, True, True, TAG, ["core.py", "plugin.py"], False, True,
        ["auto_mas_maa_adapter-0.1.7-py3-none-any.whl"], 0, True, [], 3, True, "v5.10.0", 0, True, 2, True, True, [], True, 2, True))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_preupdate_schedule_and_session,
        _part_preupdate_automas_v510,
        _part_preupdate_okww_and_deps,
        _part_gameupdate_endfield_and_boot,
        _part_gameupdate_wait_and_restore,
        _part_efstart_and_windowed_launch,
        _part_automas_keeper_and_boot,
        _part_automas_venv_hooks,
        _part_masconfig_and_users,
        _part_mascontract_and_v58,
        _part_automas_contract_watch,
    ]))
