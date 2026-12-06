"""Run the parts of a merged test file one after another, each as if it were its own file,
and the helpers every part shares (dispatches relay-slim-round1-1108 / round2-1108).
"""
from __future__ import annotations

import atexit
import gzip
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
from pathlib import Path

# relay/tests/ only. relay/ itself is not put here: each part adds it as its file did, and a
# part may test what happens before it is there (test_deploy's deploy_watch part reads a cap
# from a relay folder that does not exist and wants ModuleNotFoundError).
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))


_MADE: list[str] = []
_FX_CACHE: dict[str, Path] = {}
_FX_DATA: dict[str, dict[str, str]] | None = None
_TESTS_DIR = Path(__file__).resolve().parent

# Config.alert_push_url defaults to the real Mac (macpush.py): a test alarm must
# never be POSTed there. A test that exercises the push sets its own URL.
os.environ.setdefault("ARK_ALERT_PUSH_URL", "")
os.environ.setdefault("ARK_FRIEND_NOTIFY_URL", "")
os.environ.setdefault("ARK_AK_ACTIVITY_NO_NET", "1")
# The Mac scripts a test runs (winps.sh, estop.sh ...) log each call to
# ~/.cache/ark-relay/mac_actions.log (scripts/mac/lib/mac-action-log.sh), the file read to
# find out who touched the game PC. Test calls go nowhere; a test of the log sets its own.
os.environ["ARK_ACTION_LOG"] = os.devnull


def _fast_darwin_path() -> None:
    """Bypass macOS /usr/bin/{git,python3} xcrun trampolines in test subprocesses without
    altering any tested behavior (real Xcode/CLT git and active Homebrew python3)."""
    if sys.platform != "darwin":
        return
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    add: list[str] = []
    py_dir = str(Path(sys.executable).parent)
    if py_dir and py_dir not in parts:
        add.append(py_dir)
    if shutil.which("git") == "/usr/bin/git":
        try:
            r = subprocess.run(["xcrun", "-f", "git"], capture_output=True, text=True, timeout=5)
            git_dir = str(Path(r.stdout.strip()).parent) if r.returncode == 0 and r.stdout.strip() else ""
        except (OSError, subprocess.SubprocessError):
            git_dir = ""
        if git_dir and git_dir not in parts and git_dir not in add:
            add.append(git_dir)
    if add:
        os.environ["PATH"] = os.pathsep.join(add + parts)


_fast_darwin_path()


def tmpdir(prefix: str = "arktest-") -> Path:
    d = tempfile.mkdtemp(prefix=prefix)
    _MADE.append(d)
    return Path(d)


def fx_dir(anchor: object, kind: str) -> Path:
    """Materialize the test sample catalog `fx_<kind>.json` once per process and return its root."""
    _ = anchor
    if kind in _FX_CACHE:
        return _FX_CACHE[kind]
    out = tmpdir(f"arkfx-{kind}-")
    global _FX_DATA  # noqa: PLW0603
    if _FX_DATA is None:
        sf = _TESTS_DIR / "fx_samples.json"
        _FX_DATA = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}
    for rel, content in (_FX_DATA.get(kind) or {}).items():
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if rel.endswith(".gz"):
                dest.write_bytes(gzip.compress(content.encode("utf-8"), mtime=0))
            else:
                dest.write_bytes(content.encode("utf-8"))
    native_dir = _TESTS_DIR / kind
    if native_dir.is_dir():
        for src in native_dir.rglob("*"):
            if src.is_file():
                dest = out / src.relative_to(native_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
    _FX_CACHE[kind] = out
    return out


@atexit.register
def _cleanup() -> None:
    """Remove the test's directories once the test is over."""
    logging.disable(logging.CRITICAL)
    if os.environ.get("ARK_KEEP_TMP"):
        return
    for d in _MADE:
        shutil.rmtree(d, ignore_errors=True)


def dump_yaml(doc: dict) -> str:
    """Serialize a Python dict/list structure to clean YAML 1.2 text using ruamel.yaml."""
    import io
    from ruamel.yaml import YAML

    y = YAML(typ="safe")
    y.default_flow_style = False
    y.allow_unicode = True
    y.width = 4096
    buf = io.StringIO()
    y.dump(doc, buf)
    return buf.getvalue()


def mas_coll(items: list[tuple[str, str, dict]]) -> dict:
    """Build an AUTO-MAS native {'order': [{'uid', 'type'}], 'data': {uid: body}} collection."""
    return {
        "order": [{"uid": uid, "type": kind} for uid, kind, _ in items],
        "data": {uid: body for uid, _, body in items},
    }


def mas_script(uid: str, kind: str, body: dict, *, users: list[tuple[str, dict]] | tuple = ()) -> tuple[str, str, dict]:
    """Build one scripts.yaml entry with users placed under the schema key for `kind`
    (MaaConfig -> `users`, MaaEndConfig / OkwwConfig -> `UserData`). Pass `users=None` to omit."""
    out = dict(body)
    if users is not None:
        user_kind = {"MaaConfig": "MaaUserConfig", "MaaEndConfig": "MaaEndUserConfig",
                     "OkwwConfig": "OkwwUserConfig"}.get(kind, "UserConfig")
        ukey = "users" if kind == "MaaConfig" else "UserData"
        out[ukey] = mas_coll([(u_uid, user_kind, u_body) for u_uid, u_body in users])
    return (uid, kind, out)


def mas_queue(uid: str, info: dict, *, times: list[tuple[str, dict]] = (),
              items: list[tuple[str, dict]] = ()) -> tuple[str, str, dict]:
    """Build one queues.yaml entry in native {order, data} shape."""
    t_rows = [(tid, "TimeSet", t_body if "Info" in t_body else {"Info": dict(t_body)})
              for tid, t_body in times]
    i_rows = [(iid, "QueueItem", i_body if "Info" in i_body else {"Info": dict(i_body)})
              for iid, i_body in items]
    return (uid, "QueueConfig", {
        "Info": dict(info),
        "TimeSet": mas_coll(t_rows),
        "QueueItem": mas_coll(i_rows),
    })


def write_mas_yaml(automas_dir: Path, *, scripts: dict | list | tuple | None = None,
                   queues: dict | list | tuple | None = None,
                   plans: dict | list | tuple | None = None) -> Path:
    """Write native AUTO-MAS v5.10 YAML files under `<automas_dir>/config/`.
    Each argument may be an already-built {'order', 'data'} mapping or a sequence of
    (uid, kind, body) tuples."""
    cfg = Path(automas_dir) / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    for name, value in (("scripts.yaml", scripts), ("queues.yaml", queues), ("plans.yaml", plans)):
        if value is not None:
            doc = value if isinstance(value, dict) else mas_coll(list(value))
            (cfg / name).write_text(dump_yaml(doc), encoding="utf-8")
    return cfg


def copy_automas_yaml(src_dir: Path, dst_dir: Path | None = None) -> Path:
    """Copy a fixture AUTO-MAS directory into `dst_dir` (or a new tmpdir), converting any
    legacy v5.7 config/{ScriptConfig,QueueConfig,PlanConfig}.json into native v5.10
    {order, data} config/{scripts,queues,plans}.yaml (with MaaConfig users under `users:`
    and MOVED keys placed in Stage/Task)."""
    import copy as _copy

    MOVED = {
        "Stage": "Stage", "Stage_1": "Stage", "Stage_2": "Stage", "Stage_3": "Stage",
        "StageMode": "Stage", "MedicineNumb": "Stage", "SeriesNumb": "Stage",
        "Annihilation": "Task", "AnnihilationStartWeekday": "Task",
        "InfrastMode": "Task", "InfrastName": "Task",
    }

    def _to_coll(raw: dict, default_kind: str = "") -> dict:
        insts = raw.get("instances")
        order, data = [], {}
        if isinstance(insts, list):
            for entry in insts:
                if not isinstance(entry, dict) or not entry.get("uid"):
                    continue
                uid = str(entry["uid"])
                if uid in raw and isinstance(raw[uid], dict):
                    order.append({"uid": uid, "type": entry.get("type") or default_kind})
                    data[uid] = _copy.deepcopy(raw[uid])
        else:
            for uid, node in raw.items():
                if uid != "instances" and isinstance(node, dict):
                    order.append({"uid": str(uid), "type": default_kind})
                    data[str(uid)] = _copy.deepcopy(node)
        return {"order": order, "data": data}

    src = Path(src_dir)
    dst = Path(dst_dir) if dst_dir is not None else tmpdir("automas-yaml-")
    dst.mkdir(parents=True, exist_ok=True)
    for child in src.iterdir():
        if child.name == "config":
            continue
        target = dst / child.name
        if child.is_dir():
            shutil.copytree(child, target, dirs_exist_ok=True)
        else:
            shutil.copy2(child, target)
    src_cfg = src / "config" if (src / "config").is_dir() else src
    dst_cfg = dst / "config"
    dst_cfg.mkdir(parents=True, exist_ok=True)

    for old_name, new_name, default_kind in (
        ("ScriptConfig.json", "scripts.yaml", ""),
        ("QueueConfig.json", "queues.yaml", "QueueConfig"),
        ("PlanConfig.json", "plans.yaml", "MaaPlanConfig"),
    ):
        src_yaml = src_cfg / new_name
        src_json = src_cfg / old_name
        if src_yaml.is_file():
            shutil.copy2(src_yaml, dst_cfg / new_name)
            continue
        if not src_json.is_file():
            continue
        raw = json.loads(src_json.read_text(encoding="utf-8"))
        coll = _to_coll(raw, default_kind)
        for entry in coll["order"]:
            uid, kind = entry["uid"], entry["type"]
            node = coll["data"][uid]
            subs = node.pop("SubConfigsInfo", None)
            if isinstance(subs, dict):
                for sub_key, sub_val in subs.items():
                    if not isinstance(sub_val, dict):
                        continue
                    sub_coll = _to_coll(sub_val, sub_key)
                    if old_name == "ScriptConfig.json" and sub_key == "UserData" and kind == "MaaConfig":
                        for u in sub_coll["data"].values():
                            info = u.get("Info")
                            if isinstance(info, dict):
                                for k in [k for k in info if k in MOVED]:
                                    u.setdefault(MOVED[k], {})[k] = info.pop(k)
                        node["users"] = sub_coll
                    else:
                        node[sub_key] = sub_coll
        (dst_cfg / new_name).write_text(dump_yaml(coll), encoding="utf-8")
    return dst


def stagegate_fx():
    """Shared MAA stage-gate and AUTO-MAS config fixture builders."""
    yw_morning = ("YW-6", "YW-7", "YW-8")
    yw_afternoon = ("YW-6", "YW-7", "YW-8", "YW-4", "YW-*@SideStoryStage", "YW-OpenOpt", "YW-Open", "YW-OpenOcr")
    tasks_json = ("LastOrCurBattleBegin", "StageBegin", "Episode1", "Episode12", "Episode15",
                  "ChapterDifficultyHard", "ChapterDifficultyNormal",
                  "ChangeToRaidDifficulty", "RaidConfirm", "ChangeToNormalDifficulty")

    def _write(path: Path, keys) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({k: {"algorithm": "JustReturn"} for k in keys}), encoding="utf-8")

    def maa_dir(root: Path, yw=yw_morning) -> Path:
        tasks = root / "resource" / "tasks"
        _write(tasks / "tasks.json", tasks_json)
        _write(tasks / "Stages" / "YW.json", yw)
        _write(tasks / "Stages" / "OR.json", ("OR-8", "OR-OpenOpt"))
        _write(tasks / "Roguelike" / "Sami.json", ("Sami@Roguelike@Begin",))
        _write(tasks / "MiniGame" / "Shop.json", ("MiniGame@Shop",))
        _write(root / "cache" / "resource" / "tasks" / "tasks.json", ("HotFix-1",))
        return root

    def set_yw(root: Path, yw) -> None:
        _write(root / "resource" / "tasks" / "Stages" / "YW.json", yw)

    def automas_dir(root: Path, *, stage="YW-4", stage_1="-", fight=True, mode="Fixed",
                    plan: dict | None = None, queues=None, beta3: bool = False) -> Path:
        cfg = root / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        stage_items = {"Stage": stage, "Stage_1": stage_1, "Stage_2": "-", "Stage_3": "-",
                       "StageMode": mode, "MedicineNumb": 0}
        if beta3:
            user = {"Info": {"Name": "arknights", "Base": "Shared", "Status": True, "RemainedDay": -1},
                    "Stage": {**stage_items, "SeriesNumb": "0"},
                    "Task": {"IfFight": fight, "Annihilation": "Annihilation", "IfActivityFirst": True,
                             "ActivityStageIndex": 1},
                    "Data": {"AnnihilationCompletedWeek": "2000-W01"}}
        else:
            user = {"Info": {"Name": "arknights"}, "Stage": stage_items, "Task": {"IfFight": fight}}
        maa_body: dict = {"Info": {"Name": "MAA", "Path": "D:\\ark\\maa"}}
        end_user: dict = {"Info": {"Name": "x"}, "Task": {}}
        end_body: dict = {"Info": {"Name": "MaaEnd", "Path": "D:\\ark\\maaend"}}
        if beta3:
            maa_body["Run"] = {"IfCheckGameUpdate": True, "IfAutoInstallGameApk": True}
            end_body["Game"] = {"WaitTime": 60,
                                "Path": "D:\\endfield\\Hypergryph Launcher\\games\\Endfield Game\\Endfield.exe",
                                "ControllerType": "Win32-Front", "SetResolution": False, "CloseOnFinish": True,
                                "RestoreDisplayType": "Window", "RestoreResolution": "Off"}
            end_user["Task"] = {
                "IfProtocolSpace": True, "IfAutoEssence": False, "IfAutoUseSpMedication": False,
                "SanityTaskType": "ProtocolSpace", "AutoEssenceSpecifiedLocation": ""}
        scripts = mas_coll([
            mas_script("S-MAA", "MaaConfig", maa_body, users=[("U1", user)]),
            mas_script("S-END", "MaaEndConfig", end_body, users=[("U2", end_user)]),
        ])
        sid = {"MAA": "S-MAA", "MaaEnd": "S-END"}
        queues = queues or {"早班": ("09:00", ["MAA", "MaaEnd"]), "晚班": ("21:30", ["MAA"])}
        week = {"Days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]} if beta3 else {}
        q_entries = []
        for n, (name, (hhmm, kinds)) in enumerate(queues.items()):
            uid = f"Q{n}"
            q_info = {"Name": name, "TimeEnabled": True,
                      **({"CycleEnabled": False, "AfterAccomplish": "NoAction", "StartUpMode": "Never"}
                         if beta3 else {})}
            t_list = [("T1", {"Info": {"Enabled": True, "Time": hhmm, **week}})]
            i_list = [(f"I{i}", {"Info": {"ScriptId": sid[k]},
                                 **({"Schedule": dict(week)} if beta3 else {})})
                      for i, k in enumerate(kinds)]
            q_entries.append(mas_queue(uid, q_info, times=t_list, items=i_list))
        plans_doc = None
        if plan is not None:
            if isinstance(plan, dict) and "order" in plan and "data" in plan:
                plans_doc = plan
            elif isinstance(plan, dict):
                p_items = []
                for k, v in plan.items():
                    if k == "instances" or not isinstance(v, dict):
                        continue
                    p_items.append((k, "MaaPlanConfig", v))
                plans_doc = mas_coll(p_items)
        write_mas_yaml(root, scripts=scripts, queues=mas_coll(q_entries), plans=plans_doc)
        return root

    return types.SimpleNamespace(
        YW_MORNING=yw_morning, YW_AFTERNOON=yw_afternoon, TASKS_JSON=tasks_json,
        maa_dir=maa_dir, set_yw=set_yw, automas_dir=automas_dir,
    )


def stage_mac_script(root: Path, name: str) -> Path:
    """Copy one scripts/mac/*.sh into a temp repo mirror without its HARDLOCK-1126 top guard.

    The real scripts/mac/* files stay unconditionally hard-locked (exit 75 on real invocation);
    unit tests run this staged copy solely against stubbed ssh/scp/curl and temp git dirs.
    """
    base = tmpdir(f"ark-mac-{name}-")
    mac_dir = base / "scripts" / "mac"
    mac_dir.mkdir(parents=True)
    for top in ("relay", "queue", "docs"):
        src = root / top
        if src.exists():
            os.symlink(src, base / top)
    src_mac = root / "scripts" / "mac"
    for item in src_mac.iterdir():
        if item.name != name:
            os.symlink(item, mac_dir / item.name)
    lines = (src_mac / name).read_text(encoding="utf-8").splitlines(keepends=True)
    out = []
    skip_next = False
    for ln in lines:
        if ln.startswith("# HARDLOCK-1126"):
            skip_next = True
            continue
        if skip_next and "hardlock.py" in ln:
            skip_next = False
            continue
        skip_next = False
        out.append(ln)
    dst = mac_dir / name
    dst.write_text("".join(out), encoding="utf-8")
    dst.chmod(0o755)
    return dst


__all__ = ["check", "dump_yaml", "fails", "fx_dir", "mas_coll", "mas_queue", "mas_script",
           "require", "run_parts", "stage_mac_script", "stagegate_fx", "tmpdir", "write_mas_yaml"]

# The failed checks of the part running now; emptied before each part.
fails: list[str] = []
# How long a part's own threads get to finish once it is over (a push thread delivering to
# a fake notifier ends at once; one blocked on a real wait is left, daemon as it was).
SETTLE_S = 2.0


def check(label, got, want=True):
    ok = got == want
    print(f"  {'✓' if ok else '✗'} {label}: {got!r}" + ("" if ok else f" (want {want!r})"))
    if not ok:
        fails.append(label)
    return ok


def require(name, ok, detail=""):
    print(f"  {'✓' if ok else '✗'} {name}" + ("" if ok or not detail else f": {detail}"))
    if not ok:
        fails.append(name)
    return bool(ok)


def _loggers() -> dict:
    out = {"": logging.getLogger()}
    for name, lg in logging.Logger.manager.loggerDict.items():
        if isinstance(lg, logging.Logger):
            out[name] = lg
    return out


def _snapshot() -> dict:
    mods = dict(sys.modules)
    return {
        "mods": mods,
        "dicts": {n: dict(m.__dict__) for n, m in mods.items() if m is not None and hasattr(m, "__dict__")},
        "env": dict(os.environ),
        "path": list(sys.path),
        "argv": list(sys.argv),
        "cwd": os.getcwd(),
        "loggers": {n: (list(lg.handlers), lg.level, lg.propagate, lg.disabled) for n, lg in _loggers().items()},
        "threads": set(threading.enumerate()),
    }


def _settle(s: dict) -> None:
    """Close what the part left running while its modules are still loaded."""
    before = {id(h) for handlers, *_ in s["loggers"].values() for h in handlers}
    for lg in _loggers().values():
        for h in list(lg.handlers):
            if id(h) not in before:
                try:
                    h.close()
                except Exception:  # noqa: BLE001 - a handler that cannot close is dropped all the same
                    pass
    ew = sys.modules.get("ark_relay.features.errwatch")
    h = (getattr(ew, "_handler", None) or [None])[0] if ew is not None else None
    if h is not None:
        try:
            h.close()
        except Exception:  # noqa: BLE001
            pass
    wmod = sys.modules.get("ark_relay.core.watch")
    if wmod is not None and callable(getattr(wmod, "stop_all", None)):
        try:
            wmod.stop_all(timeout=1.5)
        except Exception:  # noqa: BLE001
            pass
    cwmod = sys.modules.get("ark_relay.features.maaend_watchdog")
    if cwmod is not None and callable(getattr(cwmod, "stop_all", None)):
        try:
            cwmod.stop_all(timeout=1.5)
        except Exception:  # noqa: BLE001
            pass
    end = time.monotonic() + SETTLE_S
    for t in [t for t in threading.enumerate() if t not in s["threads"]]:
        t.join(max(0.0, end - time.monotonic()))


# Packages with C extensions cannot be imported a second time in one process (numpy:
# 「cannot load module more than once per process」), so a part that imports one first must
# not take it away from the parts after it. They hold no state a part could leave behind.
_KEEP_LOADED = ("numpy", "PIL")


def _restore(s: dict) -> None:
    for name in [n for n in sys.modules if n not in s["mods"]]:
        if name.split(".")[0] in _KEEP_LOADED:
            continue
        del sys.modules[name]
    for name, m in s["mods"].items():
        sys.modules[name] = m
    for name, saved in s["dicts"].items():
        m = s["mods"][name]
        try:
            cur = m.__dict__
            for k in [k for k in cur if k not in saved]:
                del cur[k]
            for k, v in saved.items():
                if cur.get(k, cur) is not v:
                    cur[k] = v
        except (TypeError, AttributeError):
            continue        # a read-only module dict holds nothing a test can swap
    sys.path[:] = s["path"]
    sys.argv[:] = s["argv"]
    os.environ.clear()
    os.environ.update(s["env"])
    os.chdir(s["cwd"])
    for name, lg in _loggers().items():
        handlers, level, propagate, disabled = s["loggers"].get(name, ([], logging.NOTSET, True, False))
        lg.handlers[:] = handlers
        lg.setLevel(level)
        lg.propagate, lg.disabled = propagate, disabled
    logging.Logger.manager._clear_cache()


def run_parts(parts) -> int:
    """Run each part in turn; 0 when every part passed, else 1. Never stops at a failed part."""
    saved_outer = list(fails)
    failed = []
    for part in parts:
        print(f"\n===== {part.__name__}", flush=True)
        fails.clear()
        snap = _snapshot()
        # Backups and state go under ARK_STATE_DIR (config.backup_file, Config.state_dir); a part
        # that picks none gets its own, so nothing lands in ./ark-state beside the tests.
        os.environ.setdefault("ARK_STATE_DIR", str(tmpdir("arkstate-")))
        code = 0
        t0 = time.monotonic()
        try:
            part()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        except BaseException:      # noqa: BLE001 - a crashing part is a failed part, the rest still run
            traceback.print_exc()
            code = 1
        finally:
            sys.stdout.flush()
            _settle(snap)
            _restore(snap)
        print(f"  ({part.__name__}: {time.monotonic() - t0:.1f} s)")
        if fails:
            print(f"  FAILED: {', '.join(fails)}")
            code = code or 1
        if code:
            failed.append(part.__name__)
    fails[:] = saved_outer
    print("\n" + (f"FAILED parts: {', '.join(failed)}" if failed else f"all {len(parts)} parts passed"))
    return 1 if failed else 0


PRIO_DARWIN_PROCESS = getattr(os, "PRIO_DARWIN_PROCESS", 4)


def wait_not_background() -> None:
    """Hold each pooled start while macOS runs this process at background priority (Game Mode):
    starting programs from there has frozen this Mac's kernel (disk-guard ProcessType=Standard rule)."""
    while sys.platform == "darwin" and os.getpriority(PRIO_DARWIN_PROCESS, 0):
        time.sleep(30)


def run_pooled(fn, items, *, max_workers: int = 6) -> list:
    """Run `fn(item)` across a thread pool, waiting out macOS background priority before every start."""
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    def _guarded(item):
        wait_not_background()
        return fn(item)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(_guarded, items))
