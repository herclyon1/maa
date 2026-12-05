"""Packaged installation layout, service stop loop, switchover, and manifest coverage."""
from __future__ import annotations

# ruff: noqa: PLC0415
import contextlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, require, run_parts, tmpdir

_SHARED = (check, fails, require, tmpdir)
RELAY = Path(__file__).resolve().parents[1]
ROOT = RELAY.parent
# deploy-pkg.sh runs on the Mac only. Its blocks run in bash on the Windows CI job printed
# nothing they were asked for (run 38360295330: every check on their output red, IndexError
# on calls[0]) and would say nothing about the Mac anyway: those checks run on the Mac (the
# deploy gate), the Windows job runs the rest of this file (pkg_deploy.py, which runs on the
# machine). The 3.0p block also runs a shell-script "python.exe" and macOS's tar flags.
ON_MAC_LIKE = sys.platform != "win32"
# relay/requirements.txt's pins as pkg_appfiles reads them (17 cross-platform + 11 win32).
_RUNTIME_PINS = {
    "comtypes": "1.5.0", "filelock": "4.3.2", "httpx": "0.29.0", "json5": "0.17.3", "msgspec": "0.22.0",
    "packaging": "26.4", "pillow": "12.3.0", "polib": "1.2.0", "psutil": "7.2.2",
    "python-statemachine": "3.2.2", "pywin32": "312", "ruamel-yaml": "0.19.1", "selectolax": "1.0.2",
    "structlog": "26.1.0", "tenacity": "9.2.1", "tree-sitter": "0.27.0", "tree-sitter-javascript": "0.25.0",
    "uiautomation": "2.0.29", "wakepy": "1.0.0", "watchdog": "7.1.1", "winrt-runtime": "4.2.1",
    **{f"winrt-windows-{n}": "4!10.0.28000.2957" for n in (
        "foundation", "foundation-collections", "globalization", "graphics-imaging", "media-ocr",
        "storage", "storage-streams")},
}


def _load(name, path):
    """Load a script outside the relay package as a module."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _quiet(fn, *args):
    """Run `fn`, return (its result, the lines it printed)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*args)
    return rc, buf.getvalue().splitlines()


# What the deploy-pkg.sh blocks run under on the Mac; each test puts its stand-ins after it.
_SH_HEAD = f"""set -euo pipefail
HERE={str(RELAY)!r}
SSH_OPTS=(-o ConnectTimeout=15)
USER_AT=Administrator@host
APP_WIN='C:\\Program Files\\ArkRelay'
PKG_DEPLOY='C:\\Users\\Administrator\\ark-pkg-deploy.py'
"""


def _bash(script: str, *args: str, **env: str):
    """`script` after _SH_HEAD in bash, $1.. = args: (exit, stdout lines); its stderr shown."""
    r = subprocess.run(["bash", "-c", _SH_HEAD + script, "step", *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env={**os.environ, **env})
    if r.stderr.strip():
        print("    bash stderr:", r.stderr.strip()[-300:])
    return r.returncode, r.stdout.splitlines()


def _raised(fn, *args, exc=Exception) -> str:
    """str() of the `exc` that fn(*args) raises; '' when it returns."""
    try:
        fn(*args)
    except exc as e:
        return str(e)
    return ""


def _iss() -> str:
    return (ROOT / "packaging" / "ark-relay.iss").read_text(encoding="utf-8-sig")


def _iss_proc(code: str, name: str) -> str:
    """The text of one procedure / function in the installer's [Code] section."""
    m = re.search(rf"\n(?:procedure|function) {name}\b.*?\nend;", code, re.S)
    return m.group(0) if m else ""


def _data_home():
    """relay/ importable and a fresh ARK_HOME with no state folder or log file named: (TMP, DATA)."""
    sys.path.insert(0, str(RELAY))
    tmp = tmpdir()
    data = tmp / "data"
    data.mkdir()
    os.environ["ARK_HOME"] = str(data)
    for k in ("ARK_STATE_DIR", "ARK_LOG_FILE"):
        os.environ.pop(k, None)
    return tmp, data


def _running(pkg_layout, app: Path, name: str, data: Path) -> Path:
    """app/versions/<name> with an app_main.py, named by current.txt, its state linked, recorded."""
    here = app / "versions" / name
    here.mkdir(parents=True)
    (here / "app_main.py").write_text(f"# v{name}\n", encoding="utf-8")
    (app / "current.txt").write_text(f"{name}\n", encoding="ascii")
    pkg_layout.link_state(here, pkg_layout.state_dir(data))
    pkg_layout.record_running_version(here)
    return here


def _part_pkg_appfiles_update():
    """A relay deploy keeps every installer-written file current, or refuses loudly."""
    import hashlib
    PD_PATH = ROOT / "scripts/windows/pkg_deploy.py"
    pd = _load("pkg_deploy", PD_PATH)
    pa = _load("pkg_appfiles", ROOT / "scripts/mac/lib/pkg_appfiles.py")
    FILES = pa.app_files()

    def sha(p: Path) -> str:
        return hashlib.sha1(p.read_bytes()).hexdigest()

    print("[every file the installer writes has an owner in the deploy]")
    dests = sorted(set(re.findall(r'^Source: "([^"]+)"', _iss(), re.M)))
    owner = {
        "legacy.py": "appfiles", "switch.py": "appfiles", "{#Stage}\\launch.py": "appfiles",
        "{#Stage}\\handover\\*": "appfiles", "{#Stage}\\watchdog\\*": "watchdog step (5.3)",
        "{#Stage}\\versions\\*": "version folder (3p/4p)", "{#Stage}\\current.txt": "commit (4p)",
        "{#Stage}\\runtime\\*": "runtime swap (3.0p/4.6p)",
    }
    check("no [Files] entry without an owner", [d for d in dests if d not in owner], [])
    check("the plain files are the ones appfiles carries",
          sorted(FILES), ["handover/automas_handover.py", "handover/leftovers.py", "handover/legacy-items.json",
                          "handover/package-items.json", "launch.py", "legacy.py", "switch.py"])
    build = (ROOT / "packaging/build.py").read_text(encoding="utf-8")
    check("build.py stages launch.py from packaging/ and handover from relay/handover",
          ('HERE / "launch.py"' in build, 'RELAY / "handover"' in build), (True, True))
    check("sources: launch.py, switch.py, legacy.py from packaging/",
          [FILES[k].relative_to(ROOT).as_posix() for k in ("launch.py", "switch.py", "legacy.py")],
          ["packaging/launch.py", "packaging/switch.py", "packaging/legacy.py"])

    def make_app(old: "dict[str, str]") -> Path:
        """A temp {app} holding the repo's files, except `old` (rel -> other content)."""
        app = tmpdir() / "ArkRelay"
        app.mkdir()
        (app / "current.txt").write_text("20261011000000\n", encoding="ascii")
        for rel, src in FILES.items():
            dst = app / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(old[rel].encode() if rel in old else src.read_bytes())
        return app

    def info_of(app: Path) -> str:
        return "\n".join(f"SHA {rel} {pd._sha1(app / rel)}" for rel in FILES)

    def stage_send(app: Path, rels, content=None):
        """What 4.5p does on the machine before `appfiles`: an empty incoming folder holding
    the files sent; returns the <rel>=<sha1> arguments (of the repo file)."""
        _quiet(pd.appfiles_stage, app)
        pairs = []
        for rel in rels:
            dst = app / pd.APPFILES_IN / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes((content or {}).get(rel, FILES[rel].read_bytes()))
            pairs.append(f"{rel}={sha(FILES[rel])}")
        return pairs

    def text(app: Path, rel: str) -> str:
        return (app / rel).read_text(encoding="utf-8")

    for rel in FILES:
        print(f"[{rel}]")
        check("unchanged: not in the deploy's list", rel in pa.changed(info_of(make_app({})), FILES), False)
        old = '{"old": true}\n' if rel.endswith(".json") else "OLD = 1\n"
        app = make_app({rel: old})
        check("changed: in the deploy's list, alone", pa.changed(info_of(app), FILES), [rel])
        rc, out = _quiet(pd.appfiles, app, stage_send(app, [rel]))
        check("changed: swapped", (rc, out), (0, [f"APPFILE {rel}", "APPFILES_OK 1"]))
        check("changed: reads back as the repo file", sha(app / rel), sha(FILES[rel]))
        check("changed: no .new and no incoming folder left",
              ((app / (rel + ".new")).exists(), (app / pd.APPFILES_IN).exists()), (False, False))
        check("changed: the deploy's list is empty now", pa.changed(info_of(app), FILES), [])
        _quiet(pd.appfiles_back, app)
        check("appfiles-back: the old one back", text(app, rel), old)
        broken = b"{not json" if rel.endswith(".json") else b"def broken(:\n"
        for label, body, meant in (("does not load", broken, broken),
                                   ("arrived damaged", FILES[rel].read_bytes()[:-1], FILES[rel].read_bytes())):
            app = make_app({rel: "OLD = 1\n"})
            stage_send(app, [rel], {rel: body})
            rc, out = _quiet(pd.appfiles, app, [f"{rel}={hashlib.sha1(meant).hexdigest()}"])
            check(f"{label}: exit 1, nothing changed",
                  (rc, out[-1].startswith("APPFILES_FAIL nothing changed"), text(app, rel)), (1, True, "OLD = 1\n"))

    print("[several at once, one of them new on the machine; appfiles-back undoes all]")
    app = make_app({"launch.py": "OLD = 1\n", "switch.py": "OLD = 2\n"})
    (app / "handover" / "leftovers.py").unlink()
    want = pa.changed(info_of(app), FILES)
    check("the three in the list", sorted(want), ["handover/leftovers.py", "launch.py", "switch.py"])
    rc, out = _quiet(pd.appfiles, app, stage_send(app, want))
    check("all swapped", (rc, out[-1]), (0, "APPFILES_OK 3"))
    _quiet(pd.appfiles_back, app)
    check("back: old contents, the new one gone",
          (text(app, "launch.py"), text(app, "switch.py"), (app / "handover" / "leftovers.py").exists()),
          ("OLD = 1\n", "OLD = 2\n", False))
    rc, out = _quiet(pd.appfiles_back, app)
    check("back again: nothing left to put back", out, ["APPFILES_BACK 0"])
    app = make_app({"launch.py": "OLD = 1\n"})
    _quiet(pd.appfiles, app, stage_send(app, ["launch.py"]))
    (app / "launch.py").write_text("NEXT = 1\n", encoding="utf-8")
    _quiet(pd.appfiles_stage, app)                       # the next deploy starts
    _quiet(pd.appfiles_back, app)
    check("an earlier deploy's backup is dropped at the next stage (back cannot restore it)",
          text(app, "launch.py"), "NEXT = 1\n")

    print("[deploy-pkg.sh 4.5p in bash: ssh and the package's Python run locally on a temp {app}]")
    pkg_sh = (ROOT / "scripts/mac/lib/deploy-pkg.sh").read_text(encoding="utf-8")
    block = pkg_sh[pkg_sh.index("# >>> appfiles step"):pkg_sh.index("# <<< appfiles step")]
    sha_fn = next(x for x in pkg_sh.splitlines() if x.startswith("pkg_sha1() "))

    def bash_appfiles(app: Path):
        td = tmpdir()
        (td / "info.txt").write_text(subprocess.run([sys.executable, str(PD_PATH), "info", str(app), *FILES],
                                                    capture_output=True, text=True).stdout, encoding="utf-8")
        changed = subprocess.run([sys.executable, str(ROOT / "scripts/mac/lib/pkg_appfiles.py"), "changed",
                                  str(td / "info.txt")], capture_output=True, text=True).stdout.strip()
        log = td / "calls"
        _, out = _bash(f"""{sha_fn}
ssh() {{ while [ "$1" = -o ]; do shift 2; done; shift; echo "ssh $*" >>{str(log)!r}; bash -c "$*"; }}
pkg_py() {{ echo "pkg_py $2" >>{str(log)!r}; local c=$2; shift 3; python3 {str(PD_PATH)!r} "$c" {str(app)!r} "$@"; }}
APPFILES_LIST=$(python3 "$HERE/../scripts/mac/lib/pkg_appfiles.py" list)
APP_CHANGED=$1
{block}
if [ -n "$APP_CHANGED" ]; then pkg_appfiles_step && echo STEP_OK || echo "STEP_FAIL $APPFILES_WHY"; else echo NOTHING; fi
""", changed)
        return changed, out, log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    if ON_MAC_LIKE:
        check("all the same: nothing in the list, no command to the machine", bash_appfiles(make_app({})),
              ("", ["NOTHING"], []))
        app = make_app({"launch.py": "OLD = 1\n", "handover/legacy-items.json": "[]\n"})
        changed, out, calls = bash_appfiles(app)
        check("two changed: the list", changed.split(), ["launch.py", "handover/legacy-items.json"])
        check("stage, one tar stream, then appfiles", [c.split()[1] for c in calls], ["appfiles-stage", "tar", "appfiles"])
        check("step OK, each file named", (out[-1], sum("APPFILE " in x for x in out)), ("STEP_OK", 2))
        check("both now the repo's", (sha(app / "launch.py"), sha(app / "handover/legacy-items.json")),
              (sha(FILES["launch.py"]), sha(FILES["handover/legacy-items.json"])))
        check("nothing else touched", pa.changed(info_of(app), FILES), [])
    else:
        print('  (skipped on Windows: see ON_MAC_LIKE)')

    print("[the runtime: a gap when it is not what the repo builds]")
    req = (ROOT / "relay/requirements.txt").read_text(encoding="utf-8")
    want_py = pa.py_version(build)
    check("requirements.txt pins read (17 cross-platform + 11 win32 markers kept)", pa.pins(req), (_RUNTIME_PINS, []))
    check("build.py PY_VERSION read", want_py, "3.14.8")
    good = ("RUNTIME_PY=3.14.8\n"
            + "".join(f"RUNTIME_PKG {k}=={v}\n" for k, v in sorted(_RUNTIME_PINS.items()))
            + "RUNTIME_PKG pip==25.0\n")
    check("the same: no gap", pa.runtime_gap(good, req, want_py), [])
    check("names compared as PEP 503 (Pillow / pillow)", pa.runtime_gap(good.replace("pillow", "Pillow"), req, want_py), [])
    check("another Python: a gap", len(pa.runtime_gap(good.replace("3.14.8", "3.14.7"), req, want_py)), 1)
    check("another Pillow: a gap naming both versions",
          pa.runtime_gap(good.replace("12.3.0", "12.2.0"), req, want_py), ["pillow 12.2.0 -> 12.3.0 (relay/requirements.txt)"])
    check("pywin32 missing: a gap", pa.runtime_gap(good.replace("RUNTIME_PKG pywin32==312\n", ""), req, want_py),
          ["pywin32 not installed -> 312 (relay/requirements.txt)"])
    check("a pin raised in the repo: a gap", len(pa.runtime_gap(good, req.replace("Pillow==12.3.0", "Pillow==12.4.0"), want_py)), 1)
    check("a new package in the repo: a gap", len(pa.runtime_gap(good, req + "\nrequests==2.32.0\n", want_py)), 1)
    check("a loose requirement cannot be checked: a gap", len(pa.runtime_gap(good, req + "\nrequests>=2\n", want_py)), 1)
    check("a Linux-only line is not for the machine", pa.runtime_gap(good, req + '\nuvloop==0.21; sys_platform == "linux"\n', want_py), [])
    check("info without runtime lines: a gap", len(pa.runtime_gap("", req, want_py)) >= 1, True)
    out = subprocess.run([sys.executable, str(PD_PATH), "info", str(make_app({}))], capture_output=True, text=True).stdout
    check("pkg_deploy.py info reports the runtime it runs on", f"RUNTIME_PY={sys.version.split()[0]}" in out.splitlines(), True)

    print("[the order in deploy-pkg.sh]")
    anchors = ['info "$APP_WIN" $(cut -f1 <<<"$APPFILES_LIST")', "runtime-gap \"$GATED/pkg-info.txt\"",
               'pkg_py "$PKG_DEPLOY" stage "$APP_WIN"', 'pkg_py "$PKG_DEPLOY" commit "$APP_WIN"',
               "\n  if ! pkg_appfiles_step; then", "\nPKG_ENC=", "$WATCH_S\" deploy --pkg",
               'BACK=$(pkg_py "$PKG_DEPLOY" back "$APP_WIN" "$PREV"', 'appfiles-back "$APP_WIN" | tail -1 | sed \'s/^/    /\'',
               "\npkg_watchdog_step \"$WD_SHA\"\n"]
    pos = [pkg_sh.find(a) for a in anchors]
    check("every anchor there", [a for a, p in zip(anchors, pos, strict=True) if p < 0], [])
    check("info -> runtime gate -> stage -> commit -> 4.5p -> restart -> watch -> rollback (with appfiles-back) -> 5.3",
          pos == sorted(pos), True)
    fail45 = pkg_sh[pkg_sh.find("\n  if ! pkg_appfiles_step; then"):pkg_sh.find("APPFILES_SWAPPED=1")]
    check("4.5p failed: appfiles-back, current.txt back, exit 8 (no restart)",
          ("appfiles-back" in fail45, 'back "$APP_WIN" "$PREV"' in fail45, "exit 8" in fail45, "pkg_restart" in fail45),
          (True, True, True, False))


def _part_pkg_install_messages():
    """What the installer and switch.py tell him matches what they did."""
    code = _iss().split("[Code]", 1)[1]
    switch_src = (ROOT / "packaging" / "switch.py").read_text(encoding="utf-8")

    def boxes(body: str) -> "list[str]":
        """The text of each MsgBox in `body`, its string pieces joined."""
        return ["".join(re.findall(r"'([^']*)'", m.group(1))) for m in re.finditer(r"MsgBox\((.*?),\s*mb\w+,", body, re.S)]

    print("[a failed switch-over: the box says what happened]")
    texts = boxes(_iss_proc(code, "CurStepChanged"))
    check("CurStepChanged has message boxes", len(texts) >= 1, True)
    check("no box says the old relay took over", [t for t in texts if "退回老中继" in t], [])
    failed_box = next((t for t in texts if "新中继没有装好" in t), "")
    check("the failed-switch box says the new relay was switched on again", "重新打开" in failed_box, True)
    check("the failed-switch box names launch.py rollback", "launch.py" in failed_box and "rollback" in failed_box, True)
    check("the failed-switch box points at switch.log", "switch.log" in failed_box, True)

    print("[a cancelled upgrade whose resume failed: a restart, not a re-login]")
    # switch.py stop writes the stop marker; a resume that fails before start_watchdog leaves
    # it, and the relay's guard leaves the watchdog down until the next boot (switch.py
    # WATCHDOG_MARKER), so a re-login brings back the relay but not its watchdog.
    resume_box = " ".join(boxes(_iss_proc(code, "DeinitializeSetup")))
    check("the failed-resume box does not promise a re-login", "重新登录" in resume_box, False)
    check("the failed-resume box says a restart brings it back", "重启电脑" in resume_box, True)

    print("[switch.py's own lines say the same]")
    for phrase in ("reverting to the old relay", "the old relay back on", "退回老中继"):
        check(f"switch.py no longer prints {phrase!r}", phrase in switch_src.split('"""', 2)[2], False)


def _part_pkg_layout_names():
    """Every pkg_layout name the packaged relay's callers use exists in pkg_layout.py."""
    import ast
    CALLERS = {
        RELAY / "app_main.py": "pkg_layout",
        ROOT / "scripts" / "windows" / "pkg_deploy.py": "pl",
    }
    tree = ast.parse((RELAY / "pkg_layout.py").read_text(encoding="utf-8"))
    defined = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    defined |= {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                if isinstance(t, ast.Name)}
    defined |= {a.asname or a.name for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in n.names}
    for path, alias in CALLERS.items():
        used = set(re.findall(rf"\b{alias}\.([A-Za-z_]\w*)", path.read_text(encoding="utf-8")))
        missing = sorted(used - defined)
        print(f"{'ok' if not missing else 'FAIL'} {path.name}: uses {sorted(used)}; missing {missing}")
        if not used:
            fails.append(f"{path.name}: no {alias}.x use found (alias changed?)")
        if missing:
            fails.append(f"{path.name}: {missing}")


def _part_pkg_pin_whole_write():
    """The rollback pin and current.txt are written whole: temp file, then os.replace."""
    sys.path.insert(0, str(RELAY))
    import pkg_layout

    def cut_short(fn, *args):
        """fn(*args) with the power cut before its os.replace."""
        with mock.patch.object(os, "replace", side_effect=OSError("power cut")), contextlib.suppress(OSError):
            fn(*args)

    code = tmpdir()
    (code / "state").mkdir()
    pkg_layout._pin(code, 20261012111426)
    check("pin written", pkg_layout._pinned(code), 20261012111426)
    cut_short(pkg_layout._pin, code, 20261012130559)
    check("a write cut before the swap keeps the old pin", pkg_layout._pinned(code), 20261012111426)
    app = tmpdir()
    pkg_layout._set_current(app, "20261012111426")
    cut_short(pkg_layout._set_current, app, "20261012130559")
    check("a write cut before the swap keeps current.txt", pkg_layout.current(app), "20261012111426")
    pkg_layout._pin(code, 0)
    check("pin 0 removes the file", (code / "state" / pkg_layout.PIN_FILE).exists(), False)

    # 清单-1108 A-07: after a rollback the record names the code that runs, and the pin is
    # the floor selfupdate.check compares against (the version rolled away from is not new).
    from ark_relay.features import selfupdate
    here = tmpdir() / "20261012111426"
    (here / "state").mkdir(parents=True)
    pkg_layout._pin(here, 20261012130559)
    pkg_layout.record_running_version(here)
    check("a rolled-back relay records the version it runs", selfupdate._applied_version(here), 20261012111426)
    check("…and check counts from the version it rolled away from", selfupdate._rollback_floor(here), 20261012130559)
    check("no pin: no floor", selfupdate._rollback_floor(tmpdir()), 0)


def _part_pkg_runtime_update():  # noqa: C901
    """A relay deploy swaps the installed relay's runtime when it is not what the repo builds."""
    import json
    import zipfile
    PD_PATH = ROOT / "scripts/windows/pkg_deploy.py"
    pd = _load("pkg_deploy", PD_PATH)
    pa = _load("pkg_appfiles", ROOT / "scripts/mac/lib/pkg_appfiles.py")
    build = _load("build", ROOT / "packaging/build.py")
    WANT_PY = pa.py_version((ROOT / "packaging/build.py").read_text(encoding="utf-8"))
    PINS = build.runtime_pins()

    print("[build.py: what the runtime is built from]")
    check("PY_VERSION", build.PY_VERSION, "3.14.8")
    check("the embeddable zip of that version", build.EMBED_URL.endswith(f"/{build.PY_VERSION}/python-{build.PY_VERSION}-embed-amd64.zip"), True)
    check("pins from requirements.txt's Windows lines (all 28 runtime pins included)",
          PINS, [f"{k}=={v}" for k, v in sorted(_RUNTIME_PINS.items())])
    for wf in ("relay-windows.yml", "package-windows.yml", "package-switch.yml"):
        got = re.findall(r"python-version: '([^']+)'", (ROOT / ".github/workflows" / wf).read_text(encoding="utf-8"))
        # relay-windows.yml sets it up once per job (tests, day-replay); each must be the same.
        check(f"{wf} sets up the same Python", sorted(set(got)) if got else got, [build.PY_VERSION])

    print("[build.py stage_runtime: pins as arguments, laid out as the installer has it]")
    td = tmpdir()
    cache = td / "cache"
    cache.mkdir()
    with zipfile.ZipFile(cache / Path(build.EMBED_URL).name, "w") as z:
        z.writestr("python.exe", "EXE")
        z.writestr("python314._pth", "python314.zip\n.\n\n# Uncomment to run site.main() automatically\n#import site\n")
    calls = []

    def fake_run(cmd, check=False, **kw):
        calls.append(cmd)
        site = Path(cmd[cmd.index("--target") + 1])
        (site / "pywin32_system32").mkdir(parents=True)
        (site / "pywin32_system32" / "pywintypes314.dll").write_text("DLL")
        (site / "win32").mkdir()
        (site / "win32" / "pythonservice.exe").write_text("SVC")
        return subprocess.CompletedProcess(cmd, 0)

    with mock.patch.object(build.subprocess, "run", fake_run):
        py = build.stage_runtime(td / "out", cache)
    cmd = calls[0]
    check("one pip run, the pins as arguments, no -r", (len(calls), cmd[-len(PINS):], "-r" in cmd), (1, PINS, False))
    check("for the machine: win_amd64, cp, this Python version",
          (cmd[cmd.index("--platform") + 1], cmd[cmd.index("--implementation") + 1], cmd[cmd.index("--python-version") + 1]),
          ("win_amd64", "cp", build.PY_VERSION))
    check("returns runtime/python", py, td / "out" / "runtime" / "python")
    check("._pth opened to site-packages, site imported",
          (py / "python314._pth").read_text(encoding="utf-8").splitlines()[-2:], ["Lib\\site-packages", "import site"])
    check("pywin32's DLLs and pythonservice.exe next to python.exe",
          ((py / "pywintypes314.dll").is_file(), (py / "pythonservice.exe").is_file()), (True, True))

    # ---------- the machine side, with the services and processes stood in ----------

    def probe_json(py, pkgs):
        return py, dict(pkgs)

    BASE_PKGS = {
        "comtypes": "1.5.0", "filelock": "4.3.2", "httpx": "0.29.0", "json5": "0.17.3",
        "msgspec": "0.22.0", "packaging": "26.4", "Pillow": "12.3.0", "polib": "1.2.0",
        "psutil": "7.2.2", "python-statemachine": "3.2.2", "pywin32": "312",
        "ruamel.yaml": "0.19.1", "selectolax": "1.0.2", "structlog": "26.1.0",
        "tenacity": "9.2.1", "tree-sitter": "0.27.0", "tree-sitter-javascript": "0.25.0",
        "uiautomation": "2.0.29", "wakepy": "1.0.0", "watchdog": "7.1.1", "winrt-runtime": "4.2.1",
        **{f"winrt-Windows.{n}": "4!10.0.28000.2957" for n in (
            "Foundation", "Foundation.Collections", "Globalization", "Graphics.Imaging", "Media.Ocr",
            "Storage", "Storage.Streams")},
    }
    GOOD = probe_json(WANT_PY, {**BASE_PKGS, "pip": "25.0"})
    OLD = probe_json("3.14.7", {**BASE_PKGS, "pywin32": "311"})

    class FakeRuntime:
        """Records each call. probe answers by what the python.exe probed holds (OLD / NEW);
    holders() returns `busy` that many times before it is empty."""

        def __init__(self, kind="AUTO", busy=0, new=GOOD, fail=()):
            self.kind, self.busy, self.new, self.fail = kind, busy, new, set(fail)
            self.calls = []

        def start_type(self):
            self.calls.append("start_type")
            return self.kind

        def stop_watchdog(self):
            self.calls.append("stop_watchdog")
            return "stuck" if "stop_watchdog" in self.fail else ""

        def start_watchdog(self):
            self.calls.append("start_watchdog")
            if "start_watchdog" in self.fail:
                self.fail.discard("start_watchdog")       # the start on the previous runtime works
                return "stopped again during its start"
            return ""

        def stop_relay(self):
            self.calls.append("stop_relay")
            if "stop_relay" in self.fail:
                raise FileNotFoundError(2, "The system cannot find the file specified")
            return ""

        def holders(self):
            self.calls.append("holders")
            if self.busy == "always" or self.busy > 0:
                if self.busy != "always":
                    self.busy -= 1
                return ["5912 pythonw.exe"]
            return []

        def probe(self, exe):
            what = Path(exe).read_text(encoding="utf-8")
            self.calls.append(("probe", what))
            if "probe" in self.fail:
                raise OSError("exit 3221225781")
            return self.new if what == "NEW" else OLD

        def sleep(self, s):
            pass

    def make_app(*, staged=True):
        """A temp {app}: runtime\\python (OLD) and, staged, runtime\\.incoming with python\\
    (NEW) and files.sha1 as the deploy sends them."""
        app = tmpdir() / "ArkRelay"
        cur = app / "runtime" / "python"
        (cur / "Lib").mkdir(parents=True)
        (cur / "python.exe").write_text("OLD", encoding="utf-8")
        (cur / "pythonservice.exe").write_text("OLDSVC", encoding="utf-8")
        (cur / "Lib" / "old.py").write_text("x = 1\n", encoding="utf-8")
        if staged:
            inc = app / "runtime" / pd.RUNTIME_IN
            new = inc / "python"
            (new / "Lib" / "site-packages").mkdir(parents=True)
            (new / "python.exe").write_text("NEW", encoding="utf-8")
            (new / "pythonservice.exe").write_text("NEWSVC", encoding="utf-8")
            (new / "Lib" / "site-packages" / "pywintypes.py").write_text("y = 2\n", encoding="utf-8")
            (inc / pd.RUNTIME_LIST).write_text("\n".join(pa.runtime_list(new)) + "\n", encoding="utf-8")
        return app

    def tree(folder: Path):
        return {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8")
                for p in sorted(folder.rglob("*")) if p.is_file()} if folder.is_dir() else None

    def swap(app, ops):
        return _quiet(pd.runtime_swap, app, WANT_PY, PINS, ops)

    OLD_TREE = {"Lib/old.py": "x = 1\n", "python.exe": "OLD", "pythonservice.exe": "OLDSVC"}
    NEW_TREE = {"Lib/site-packages/pywintypes.py": "y = 2\n", "python.exe": "NEW", "pythonservice.exe": "NEWSVC"}

    print("[runtime-check: the runtime sent, checked and run before anything changes]")
    app, ops = make_app(), FakeRuntime()
    rc, out = _quiet(pd.runtime_check, app, WANT_PY, PINS, ops)
    check("complete and the one wanted: ready, its python.exe named",
          (rc, out[-1]), (0, f"RUNTIME_READY={app / 'runtime' / pd.RUNTIME_IN / 'python' / 'python.exe'}"))
    check("every file counted", out[0], "RUNTIME_FILES 3")
    check("only the new python.exe was run, nothing stopped", ops.calls, [("probe", "NEW")])
    check("runtime\\python untouched", tree(app / "runtime" / "python"), OLD_TREE)
    for label, damage, want in (
            ("a file arrived damaged", lambda inc: (inc / "python" / "python.exe").write_text("NEX", encoding="utf-8"), "file(s) wrong"),
            ("a file not in the list", lambda inc: (inc / "python" / "extra.dll").write_text("?", encoding="utf-8"), "not listed: extra.dll"),
            ("a listed file missing", lambda inc: (inc / "python" / "Lib" / "site-packages" / "pywintypes.py").unlink(), "pywintypes.py: MISSING"),
            ("no list", lambda inc: (inc / pd.RUNTIME_LIST).unlink(), "no files.sha1")):
        app, ops = make_app(), FakeRuntime()
        damage(app / "runtime" / pd.RUNTIME_IN)
        rc, out = _quiet(pd.runtime_check, app, WANT_PY, PINS, ops)
        check(f"{label}: refused, nothing run", (rc, out[-1].startswith("RUNTIME_FAIL nothing changed"), want in out[-1], ops.calls),
              (1, True, True, []))
    for label, ops, want in (
            ("another Python", FakeRuntime(new=probe_json("3.14.7", BASE_PKGS)), "Python 3.14.7 != " + WANT_PY),
            ("pywin32 not the pin", FakeRuntime(new=probe_json(WANT_PY, {**BASE_PKGS, "pywin32": "311"})), "pywin32 311 != 312"),
            ("it does not run", FakeRuntime(fail={"probe"}), "does not run")):
        rc, out = _quiet(pd.runtime_check, make_app(), WANT_PY, PINS, ops)
        check(f"{label}: refused", (rc, want in out[-1]), (1, True))
    check("names compared as PEP 503",
          pd.runtime_gaps(probe_json(WANT_PY, {
              **BASE_PKGS, "FileLock": "4.3.2", "PILLOW": "12.3.0", "PSUTIL": "7.2.2",
              "Python_StateMachine": "3.2.2", "PyWin32": "312", "Ruamel_YAML": "0.19.1",
              "Tree_Sitter": "0.27.0", "Tree_Sitter_JavaScript": "0.25.0",
          }), WANT_PY, PINS), [])

    print("[runtime: different = copy beside, stop, two renames, verify, watchdog on the new one]")
    app, ops = make_app(), FakeRuntime(busy=2)
    rc, out = swap(app, ops)
    check("exit 0, swapped", (rc, out[-1]), (0, f"RUNTIME=swapped {WANT_PY} {' '.join(PINS)}"))
    check("calls in order: watchdog stopped first, waited until nothing runs from it, the new one probed, watchdog started",
          ops.calls, ["start_type", "stop_watchdog", "stop_relay", "holders", "holders", "holders", ("probe", "NEW"), "start_watchdog"])
    check("steps printed in order", [x for x in out if x.startswith("RUNTIME_STEP")],
          ["RUNTIME_STEP copy", "RUNTIME_STEP stop", "RUNTIME_STEP rename", "RUNTIME_STEP verify", "RUNTIME_STEP watchdog"])
    check("no python.next left", (app / "runtime" / pd.RUNTIME_NEXT).exists(), False)
    check("runtime\\python is the new one", tree(app / "runtime" / "python"), NEW_TREE)
    check("the old one is python.prev", tree(app / "runtime" / pd.RUNTIME_PREV), OLD_TREE)
    check(".incoming kept (it is the swap's interpreter, and runtime-back's)",
          tree(app / "runtime" / pd.RUNTIME_IN / "python"), NEW_TREE)
    rc, out = _quiet(pd.runtime_back, app, FakeRuntime())
    check("runtime-back after it: the old one back", (rc, out[-1], tree(app / "runtime" / "python")),
          (0, "RUNTIME_BACK restored", OLD_TREE))
    check("runtime-back: the new one kept as python.failed", tree(app / "runtime" / pd.RUNTIME_FAILED), NEW_TREE)
    ops = FakeRuntime(kind="DISABLED")
    rc, out = swap(make_app(), ops)
    check("watchdog disabled (a revert): swapped, the watchdog neither stopped nor started",
          (rc, ops.calls), (0, ["start_type", "stop_relay", "holders", ("probe", "NEW")]))

    print("[runtime: a failure before the rename changes nothing]")
    app, ops = make_app(staged=False), FakeRuntime()
    rc, out = swap(app, ops)
    check("nothing staged: exit 1, no call at all", (rc, ops.calls, tree(app / "runtime" / "python")), (1, [], OLD_TREE))
    app, ops = make_app(), FakeRuntime(busy="always")
    rc, out = swap(app, ops)
    check("still running from it after the stops: exit 1, nothing changed, the watchdog started again",
          (rc, out[-2].startswith("RUNTIME_FAIL stop: still running"), ops.calls[-1], tree(app / "runtime" / "python"),
           (app / "runtime" / pd.RUNTIME_PREV).exists()), (1, True, "start_watchdog", OLD_TREE, False))
    check("waited RUNTIME_FREE_S looks", ops.calls.count("holders"), pd.RUNTIME_FREE_S)
    app, ops = make_app(), FakeRuntime(fail={"stop_watchdog"})
    rc, out = swap(app, ops)
    check("watchdog does not stop: exit 1, the relay not even stopped, nothing changed",
          (rc, "stop_relay" in ops.calls, tree(app / "runtime" / "python")), (1, False, OLD_TREE))
    app, ops = make_app(), FakeRuntime()
    with mock.patch.object(pd.os, "rename", side_effect=PermissionError(5, "Access is denied")) as locked:
        rc, out = swap(app, ops)
    check("the folder cannot be renamed: tried RENAME_TRIES times, exit 1, nothing changed, watchdog started",
          (locked.call_count, rc, out[-2].startswith("RUNTIME_FAIL rename"), ops.calls[-1], tree(app / "runtime" / "python")),
          (pd.RENAME_TRIES, 1, True, "start_watchdog", OLD_TREE))

    print("[runtime: a failure after the rename puts the previous runtime back]")
    for label, ops, step in (
            ("the new one is not the one wanted", FakeRuntime(new=probe_json(WANT_PY, {**BASE_PKGS, "pywin32": "311"})), "verify"),
            ("the new one does not run", FakeRuntime(fail={"probe"}), "verify"),
            ("the watchdog does not come up on it", FakeRuntime(fail={"start_watchdog"}), "watchdog")):
        app = make_app()
        rc, out = swap(app, ops)
        check(f"{label}: exit 1, failed at {step}, restored",
              (rc, out[-2].startswith(f"RUNTIME_FAIL {step}"), out[-1]), (1, True, "RUNTIME_RESTORED the previous runtime is back"))
        check(f"{label}: runtime\\python is the old one again, the new one in python.failed, no python.prev",
              (tree(app / "runtime" / "python"), tree(app / "runtime" / pd.RUNTIME_FAILED), (app / "runtime" / pd.RUNTIME_PREV).exists()),
              (OLD_TREE, NEW_TREE, False))
        check(f"{label}: stopped again before the restore, watchdog started last",
              (ops.calls.count("stop_relay"), ops.calls[-1]), (2, "start_watchdog"))

    def half_copy(src, dst, **kw):
        Path(dst).mkdir()
        (Path(dst) / "python.exe").write_text("NE", encoding="utf-8")
        raise OSError(28, "There is not enough space on the disk")

    app, ops = make_app(), FakeRuntime()
    with mock.patch.object(pd.shutil, "copytree", half_copy):
        rc, out = swap(app, ops)
    check("the copy beside it breaks half way: exit 1 before anything is stopped, the half copy gone",
          (rc, out[-1].startswith("RUNTIME_FAIL copy"), ops.calls, tree(app / "runtime" / "python"),
           (app / "runtime" / pd.RUNTIME_NEXT).exists()), (1, True, [], OLD_TREE, False))
    real_rename = os.rename

    def second_fails(src, dst):
        if Path(src).name == pd.RUNTIME_NEXT:
            raise PermissionError(5, "Access is denied", str(src))
        real_rename(src, dst)

    app = make_app()
    with mock.patch.object(pd.os, "rename", second_fails):
        rc, out = swap(app, FakeRuntime())
    check("python.next cannot take the name: restored, python.prev back as python",
          (rc, out[-2].startswith("RUNTIME_FAIL rename"), out[-1], tree(app / "runtime" / "python"),
           (app / "runtime" / pd.RUNTIME_PREV).exists()),
          (1, True, "RUNTIME_RESTORED the previous runtime is back", OLD_TREE, False))

    print("[the relay is stopped with the swap's own Python: runtime\\python may be missing then]")
    app = tmpdir() / "ArkRelay"
    with mock.patch.object(pd.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
        check("WinRuntime.stop_relay answers", pd.WinRuntime(app).stop_relay(), "")
    check("launch.py stop runs on sys.executable, not on runtime\\python\\python.exe",
          run.call_args.args[0], [sys.executable, str(app / "launch.py"), "stop"])
    app = make_app()
    (app / "runtime" / "python").rename(app / "runtime" / pd.RUNTIME_PREV)   # the swap died between its renames
    ops = FakeRuntime(fail={"stop_relay"})
    rc, out = _quiet(pd.runtime_back, app, ops)
    check("runtime-back with no runtime\\python and a relay stop that raises: still restored",
          (rc, out[-1], tree(app / "runtime" / "python"), ops.calls[-1]), (0, "RUNTIME_BACK restored", OLD_TREE, "start_watchdog"))

    print("[runtime-back, runtime-stage, runtime-done]")
    app, ops = make_app(), FakeRuntime()
    rc, out = _quiet(pd.runtime_back, app, ops)
    check("no python.prev: nothing put back, only the watchdog started (a lost answer may have stopped it)",
          (rc, out, ops.calls, tree(app / "runtime" / "python")), (0, ["RUNTIME_BACK nothing"], ["start_type", "start_watchdog"], OLD_TREE))
    app = make_app()
    for name in (pd.RUNTIME_PREV, pd.RUNTIME_FAILED):
        (app / "runtime" / name).mkdir()
        (app / "runtime" / name / "python.exe").write_text("EARLIER", encoding="utf-8")
    rc, out = _quiet(pd.runtime_stage, app)
    check("runtime-stage: an empty .incoming, an earlier change's python.prev and python.failed gone",
          (out, os.listdir(app / "runtime" / pd.RUNTIME_IN), (app / "runtime" / pd.RUNTIME_PREV).exists(),
           (app / "runtime" / pd.RUNTIME_FAILED).exists(), tree(app / "runtime" / "python")),
          ([f"RUNTIME_IN={app / 'runtime' / pd.RUNTIME_IN}"], [], False, False, OLD_TREE))
    rc, out = _quiet(pd.runtime_back, app, FakeRuntime())
    check("so a runtime-back in this deploy cannot bring back an earlier runtime", out, ["RUNTIME_BACK nothing"])
    app = make_app()
    swap(app, FakeRuntime())
    _quiet(pd.runtime_done, app)
    check("runtime-done: .incoming gone, python.prev kept",
          ((app / "runtime" / pd.RUNTIME_IN).exists(), tree(app / "runtime" / pd.RUNTIME_PREV)), (False, OLD_TREE))

    # ---------- deploy-pkg.sh in bash ----------

    pkg_sh = (ROOT / "scripts/mac/lib/deploy-pkg.sh").read_text(encoding="utf-8")

    def block(name):
        return pkg_sh[pkg_sh.index(f"# >>> {name}"):pkg_sh.index(f"# <<< {name}")]

    FAKE_BUILD = r"""#!/bin/bash
# Stands in for "python3.14 packaging/build.py --runtime-only DIR": a runtime whose
# python.exe is a shell script answering pkg_deploy.py's PROBE.
set -e
[ -n "$FAIL_BUILD" ] && { echo "pip: no matching distribution" >&2; exit 1; }
py="$3/runtime/python"
mkdir -p "$py/Lib"
printf '#!/bin/sh\necho %s\n' "'$PROBE_OUT'" >"$py/python.exe"
chmod +x "$py/python.exe"
echo SVC >"$py/pythonservice.exe"
echo "x = 1" >"$py/Lib/site.py"
"""

    def bash_prepare(app: Path, probe_out: str, fail_build=False):
        td = tmpdir()
        log = td / "calls"
        fake = td / "python-latest"
        fake.write_text(FAKE_BUILD, encoding="utf-8")
        fake.chmod(0o755)
        _, out = _bash(f"""RELAY_HOST_PY={str(fake)!r}
ssh() {{ while [ "$1" = -o ]; do shift 2; done; shift; echo "ssh $*" >>{str(log)!r}; bash -c "$*"; }}
pkg_py() {{ echo "pkg_py $2" >>{str(log)!r}; local c=$2; shift 3; /opt/homebrew/bin/python3 {str(PD_PATH)!r} "$c" {str(app)!r} "$@"; }}
{block("runtime prepare")}
if pkg_runtime_prepare; then echo "READY $RUNTIME_PY_EXE"; echo "WANT ${{RUNTIME_WANT[*]}}"; else echo "NOT_READY $RUNTIME_WHY"; fi
""", PROBE_OUT=probe_out, FAIL_BUILD="1" if fail_build else "")
        calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return out, [c.split()[1] for c in calls]

    print("[deploy-pkg.sh 3.0p in bash: built, staged, sent, checked and run on a temp {app}]")
    GOOD_JSON = json.dumps({"py": WANT_PY, "pkgs": BASE_PKGS})
    if not ON_MAC_LIKE:
        print("  (skipped on Windows: see ON_MAC_LIKE)")
    else:
        app = make_app(staged=False)
        out, calls = bash_prepare(app, GOOD_JSON)
        check("ready: the new python.exe in .incoming named", out[-2], f"READY {app / 'runtime' / pd.RUNTIME_IN / 'python' / 'python.exe'}")
        check("the wanted runtime as pkg_deploy.py takes it", out[-1], f"WANT {WANT_PY} {' '.join(PINS)}")
        check("stage, one tar stream, check", calls, ["runtime-stage", "tar", "runtime-check"])
        check("runtime\\python untouched", tree(app / "runtime" / "python"), OLD_TREE)
        app = make_app(staged=False)
        out, calls = bash_prepare(app, '{"py": "3.14.7", "pkgs": {"Pillow": "12.3.0", "pywin32": "311"}}')
        check("the machine runs a different one: not ready, said why", (out[-1].startswith("NOT_READY nothing changed: the new runtime is not the one wanted"),
                                                                         tree(app / "runtime" / "python")), (True, OLD_TREE))
        out, calls = bash_prepare(make_app(staged=False), GOOD_JSON, fail_build=True)
        check("the build fails on the Mac: not ready, no command to the machine",
              (out[-1].startswith("NOT_READY 在 Mac 上打运行环境失败"), calls), (True, []))

    print("[deploy-pkg.sh gate: the same runtime = nothing built, sent or run]")
    gate = pkg_sh[pkg_sh.index("RUNTIME_SWAP=0\n"):pkg_sh.index("INC=$(pkg_py")]

    def bash_gate(info: str, prepare_ok=True):
        td = tmpdir()
        (td / "pkg-info.txt").write_text(info, encoding="utf-8")
        return _bash(f"""GATED={str(td)!r}
PREV=20261011000000
pkg_runtime_prepare() {{ echo PREPARE_CALLED; {"true" if prepare_ok else "RUNTIME_WHY=x; false"}; }}
{gate}
echo "SWAP=$RUNTIME_SWAP"
""")

    same = (f"RUNTIME_PY={WANT_PY}\n"
            + "".join(f"RUNTIME_PKG {k.lower()}=={v}\n" for k, v in sorted(BASE_PKGS.items())))
    if ON_MAC_LIKE:
        check("the same: no prepare, no swap", bash_gate(same), (0, ["SWAP=0"]))
        rc, out = bash_gate(same.replace("pywin32==312", "pywin32==311").replace(WANT_PY, "3.14.7"))
        check("different: both gaps named, prepared, swap later", (rc, "PREPARE_CALLED" in out, out[-1], sum("->" in x for x in out)),
              (0, True, "SWAP=1", 2))
        rc, out = bash_gate(same.replace(WANT_PY, "3.14.7"), prepare_ok=False)
        check("different, not ready: exit 5 before any code is pushed", (rc, "SWAP=1" in out), (5, False))

    print("[deploy-pkg.sh 4.6p in bash: the machine's answer read]")

    def bash_swap(answer: str, info_after: str):
        td = tmpdir()
        log = td / "calls"
        (td / "answer").write_text(answer + "\n", encoding="utf-8")
        (td / "info").write_text(info_after, encoding="utf-8")
        _, out = _bash(f"""GATED={str(td)!r}
RUNTIME_PY_EXE='C:\\Program Files\\ArkRelay\\runtime\\.incoming\\python\\python.exe'
RUNTIME_WANT=({WANT_PY} {' '.join(PINS)})
pkg_py_at() {{ echo "pkg_py_at $1 $3 ${{*:4}}" >>{str(log)!r}; cat {str(td / "answer")!r}; }}
pkg_py() {{ echo "pkg_py $2" >>{str(log)!r}; cat {str(td / "info")!r}; }}
{block("runtime swap")}
if pkg_runtime_swap; then echo "SWAPPED $RUNTIME_TOUCHED"; else echo "FAILED $RUNTIME_TOUCHED $RUNTIME_WHY"; fi
""")
        return out, log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    if ON_MAC_LIKE:
        ok_answer = f"RUNTIME_STEP stop\nRUNTIME_STEP copy\nRUNTIME_STEP verify\nRUNTIME_STEP watchdog\nRUNTIME=swapped {WANT_PY}"
        out, calls = bash_swap(ok_answer, same)
        check("swapped and the same check passes on what now runs", out[-1], "SWAPPED 1")
        check("the swap runs on the new runtime's python.exe, with the wanted runtime; then info on runtime\\python",
              calls, [f"pkg_py_at C:\\Program Files\\ArkRelay\\runtime\\.incoming\\python\\python.exe runtime C:\\Program Files\\ArkRelay {WANT_PY} {' '.join(PINS)}",
                      "pkg_py info"])
        out, calls = bash_swap(ok_answer, same.replace("pywin32==312", "pywin32==311"))
        check("swapped but the check does not pass: failed", out[-1].startswith("FAILED 1 换完再核对不上：pywin32 311 -> 312"), True)
        out, calls = bash_swap("RUNTIME_STEP stop\nRUNTIME_FAIL verify: pywin32 311 != 312\nRUNTIME_RESTORED the previous runtime is back", same)
        check("the machine reports a failure: failed with its reason, no info", (out[-1], len(calls)), ("FAILED 1 verify: pywin32 311 != 312", 1))
        out, calls = bash_swap("", same)
        check("no answer (connection lost): failed, touched (the way back runs runtime-back)", out[-1].startswith("FAILED 1 机器上没给结果"), True)

    print("[the order in deploy-pkg.sh]")
    anchors = ['info "$APP_WIN" $(cut -f1 <<<"$APPFILES_LIST")', '\n  if ! pkg_runtime_prepare; then', 'pkg_py "$PKG_DEPLOY" stage "$APP_WIN"',
               'pkg_py "$PKG_DEPLOY" commit "$APP_WIN"', "\n  if ! pkg_appfiles_step; then", '\n  pkg_runtime_swap || FAILED_WHY=',
               '\nif [ -z "$FAILED_WHY" ]; then\n  echo "▶ 5/5', "\n  pkg_restart\n", "$WATCH_S\" deploy --pkg",
               '"$PKG_DEPLOY" runtime-back "$APP_WIN"', 'BACK=$(pkg_py "$PKG_DEPLOY" back "$APP_WIN" "$PREV"', "\n  exit 13\n",
               'pkg_py "$PKG_DEPLOY" runtime-done "$APP_WIN"', '\npkg_watchdog_step "$WD_SHA"\n']
    pos = [pkg_sh.find(a) for a in anchors]
    check("every anchor there", [a for a, p in zip(anchors, pos, strict=True) if p < 0], [])
    check("info -> prepare -> stage -> commit -> 4.5p -> 4.6p -> restart -> watch -> runtime-back before current.txt back -> runtime-done -> 5.3",
          pos == sorted(pos), True)
    gate_fail = pkg_sh[pkg_sh.find("\n  if ! pkg_runtime_prepare; then"):pkg_sh.find("RUNTIME_SWAP=1")]
    check("not ready: exit 5", "\n    exit 5\n" in gate_fail, True)
    way_back = pkg_sh[pkg_sh.find('if [ -n "$FAILED_WHY" ]; then\n  echo "❌❌'):pkg_sh.find("\n  exit 13\n")]
    check("the way back runs runtime-back only when this deploy touched the runtime, on the new runtime's python.exe",
          'if [ "$RUNTIME_TOUCHED" = 1 ]; then\n    echo "▶ 运行环境换回原来的' in way_back and 'pkg_py_at "$RUNTIME_PY_EXE" "$PKG_DEPLOY" runtime-back' in way_back, True)


def _part_pkg_stale_package_dirs():
    """A package that became a module leaves no directory behind to shadow the .py."""
    TMP, DATA = _data_home()
    import pkg_layout
    from ark_relay.features import selfupdate
    NEW_PHONE = b"WHERE = 'module'\n"
    LISTED = {"app_main.py", "ark_relay/__init__.py", "ark_relay/features/__init__.py",
              "ark_relay/features/phone.py", "ark_relay/features/kept/__init__.py",
              "ark_relay/features/words.txt"}

    F = "ark_relay/features/"
    OLD = {"app_main.py": "# old\n", "ark_relay/__init__.py": "", F + "__init__.py": "", F + "words.txt": "listed data\n",
           F + "phone/__init__.py": "WHERE = 'package'\n", F + "phone/phone.py": "OLD = 1\n",
           F + "phone/__pycache__/__init__.cpython-314.pyc": b"pyc", F + "phone/sub/__init__.py": "",
           F + "phone/sub/__pycache__/__init__.cpython-314.pyc": b"pyc", F + "kept/__init__.py": "K = 1\n",
           F + "kept/dropped.py": "D = 1\n", F + "kept/__pycache__/__init__.cpython-314.pyc": b"pyc",
           F + "gone/__pycache__/gone.cpython-314.pyc": b"pyc"}      # gone/: only bytecode left

    def old_tree(code: Path) -> None:
        """Before the flatten: phone is a package, and it has been imported once."""
        for rel, body in OLD.items():
            (code / rel).parent.mkdir(parents=True, exist_ok=True)
            (code / rel).write_bytes(body) if isinstance(body, bytes) else (code / rel).write_text(body, encoding="utf-8")

    def staged_for(root: Path):
        return [("ark_relay/features/phone.py", root / "ark_relay" / "features" / "phone.py", NEW_PHONE)]

    def snapshot(root: Path) -> dict:
        return {q.relative_to(root).as_posix(): q.read_bytes() for q in sorted(root.rglob("*"))
                if q.is_file() and not q.relative_to(root).as_posix().startswith("state")}

    print("[selfupdate: what the manifest no longer lists]")
    root = TMP / "inplace"
    old_tree(root)
    (root / "state").mkdir()
    (root / "loose.py").write_text("# outside the package: never pruned\n", encoding="utf-8")
    check("the old package directory, the bytecode-only directory and the dropped module, nothing else",
          selfupdate._unlisted(root, LISTED),
          ["ark_relay/features/gone/", "ark_relay/features/phone/", "ark_relay/features/kept/dropped.py"])
    check("a manifest that lists nothing of the package prunes nothing",
          selfupdate._unlisted(root, {"app_main.py", "service.py"}), [])

    print("[selfupdate: moving the old directory out fails - everything goes back]")
    before = snapshot(root)
    real_park, moved = selfupdate._park, []

    def park_fails_second(src, dst):
        moved.append(src.name)
        if len(moved) == 2:
            raise PermissionError(32, "being used by another process")
        real_park(src, dst)

    with mock.patch.object(selfupdate, "_park", park_fails_second):
        got = selfupdate._write_staged(root, staged_for(root), 200, 100, ["ark_relay/features/phone.py"], listed=LISTED)
    check("the round did not land", got, None)
    check("every file is back as it was: phone.py not created, the package and its bytecode whole", snapshot(root), before)
    check("no staging directory left", (root / selfupdate.STAGING_DIR).exists(), False)
    fail = selfupdate.take_failure(root) or {}
    check("the failure names what could not be moved", "ark_relay/features/phone/" in (fail.get("reason") or ""), True)

    print("[selfupdate: a round that lands]")
    got = selfupdate._write_staged(root, staged_for(root), 200, 100, ["ark_relay/features/phone.py"], listed=LISTED)
    feats = root / "ark_relay" / "features"
    check("what landed, then what was pruned", got,
          ["ark_relay/features/phone.py", "ark_relay/features/gone/", "ark_relay/features/phone/",
           "ark_relay/features/kept/dropped.py"])
    check("phone.py is the new module", (feats / "phone.py").read_bytes(), NEW_PHONE)
    check("ark_relay/features/phone/ is gone completely (with its __pycache__ and sub-package)", (feats / "phone").exists(), False)
    check("the bytecode-only directory is gone", (feats / "gone").exists(), False)
    check("the unlisted module in a kept package is gone", (feats / "kept" / "dropped.py").exists(), False)
    check("listed files and a kept package's __pycache__ stay",
          ((feats / "kept" / "__init__.py").exists(), (feats / "words.txt").exists(),
           (feats / "kept" / "__pycache__" / "__init__.cpython-314.pyc").exists()), (True, True, True))
    check("outside the package nothing is touched", (root / "loose.py").exists(), True)
    check("no staging directory left", (root / selfupdate.STAGING_DIR).exists(), False)
    import importlib.machinery
    spec = importlib.machinery.PathFinder.find_spec("phone", [str(feats)])
    check("Python now finds the module, not a package", (spec.origin or "").endswith("phone.py") and not spec.submodule_search_locations, True)
    check("a second round has nothing to prune", selfupdate._write_staged(root, [], 200, 200, [], listed=LISTED), [])
    check("without the manifest's paths nothing is pruned (the old call)", selfupdate._write_staged(root, [], 200, 200, []), [])

    print("[pkg_layout: the new version folder is copied from the old one]")
    app = TMP / "app"
    here = app / "versions" / "100"
    old_tree(here)
    (app / "current.txt").write_text("100\n", encoding="ascii")
    pkg_layout.link_state(here, pkg_layout.state_dir(DATA))
    pkg_layout.record_running_version(here)

    def flatten_round(code: Path) -> list[str]:
        # A check that only writes (an older selfupdate): the sweep in update is what cleans.
        (code / "ark_relay" / "features" / "phone.py").write_bytes(NEW_PHONE)
        selfupdate._remember_version(code, 200)
        return ["ark_relay/features/phone.py"]

    got = pkg_layout.update(here, flatten_round)
    new = app / "versions" / "200" / "ark_relay" / "features"
    check("update landed", (got, pkg_layout.current(app)), (["ark_relay/features/phone.py"], "200"))
    check("the new folder has phone.py", (new / "phone.py").read_bytes(), NEW_PHONE)
    check("the new folder has no ark_relay/features/phone/ at all", (new / "phone").exists(), False)
    check("the directory that held only bytecode is gone too", (new / "gone").exists(), False)
    check("a real package is kept", (new / "kept" / "__init__.py").exists(), True)
    check("the folder in use is untouched (the way back)", (here / "ark_relay" / "features" / "phone" / "__init__.py").exists(), True)

    print("[pkg_layout + selfupdate together: the copy is pruned by the manifest]")
    here2 = app / "versions" / "200"

    def real_round(code: Path) -> list[str]:
        out = selfupdate._write_staged(code, [("ark_relay/features/kept/__init__.py",
                                               code / "ark_relay" / "features" / "kept" / "__init__.py", b"K = 2\n")],
                                       300, 200, [], listed=LISTED)
        selfupdate._remember_version(code, 300)
        return out

    got = pkg_layout.update(here2, real_round)
    check("the unlisted module counts as a change and is not in the new folder",
          (got, (app / "versions" / "300" / "ark_relay" / "features" / "kept" / "dropped.py").exists()),
          (["ark_relay/features/kept/__init__.py", "ark_relay/features/kept/dropped.py"], False))


def _part_pkg_state_dir():
    """The packaged relay reads and writes its code version in one state folder."""
    TMP, DATA = _data_home()
    sys.path.insert(0, str(ROOT / "scripts" / "windows"))
    import app_main
    import pkg_deploy
    import pkg_layout
    from ark_relay.features import selfupdate
    from ark_relay.core.config import Config
    from ark_relay.core.statestore import StateStore

    def env(line=None):
        """.env holding `line` (None: as it is), ARK_STATE_DIR read again from it."""
        os.environ.pop("ARK_STATE_DIR", None)
        if line is not None:
            (DATA / ".env").write_text(line, encoding="utf-8")
        app_main._prepare_env()

    def boot_version_line() -> str:
        """What boot_stages logs as 「中继代码版本 v%s」."""
        return "v" + (StateStore(Path(Config().state_dir)).get("versions", "code") or "?")

    print("[app_main: ARK_STATE_DIR defaults to the folder selfupdate writes to]")
    check("app_main.DATA is ARK_HOME", app_main.DATA, DATA)
    env()
    check("ARK_STATE_DIR", os.environ.get("ARK_STATE_DIR"), str(DATA / "state"))
    check("Config().state_dir", Path(Config().state_dir), DATA / "state")

    print("[a version folder's state junction and the boot see the same versions.code]")
    code = TMP / "app" / "versions" / "20261011"
    code.mkdir(parents=True)
    (DATA / "state").mkdir(exist_ok=True)
    pkg_layout.link_state(code, pkg_layout.state_dir(DATA))   # a junction on Windows, a symlink here
    selfupdate._remember_version(code, 20261011)
    check("versions.code read at boot", StateStore(Path(Config().state_dir)).get("versions", "code"), "20261011")
    check("selfupdate reads it back", selfupdate._applied_version(code), 20261011)

    print("[pkg_deploy STATEDIR with no ARK_STATE_DIR in .env]")
    check("pkg_deploy._state_dir()", pkg_deploy._state_dir(), app_main.state_default(pkg_deploy.DATA))

    print("[.env naming a folder still wins]")
    env(f"ARK_STATE_DIR={TMP / 'elsewhere'}\n")
    check("ARK_STATE_DIR from .env", os.environ.get("ARK_STATE_DIR"), str(TMP / "elsewhere"))

    pkg_deploy.DATA = DATA          # C:\ProgramData\ark-relay on the machine
    for label, env_line, want in (
            ("no ARK_STATE_DIR in .env", "", DATA / "state"),
            (".env: ARK_STATE_DIR=./ark-state (the old relay's default, relative)",
             "ARK_STATE_DIR=./ark-state\n", DATA / "ark-state"),
            (".env: ARK_STATE_DIR=<absolute ark-state>",
             f"ARK_STATE_DIR={DATA / 'ark-state'}\n", DATA / "ark-state")):
        print(f"[{label}: selfupdate writes and the boot reads one folder]")
        env(env_line)
        check("ARK_STATE_DIR resolved", Path(os.environ["ARK_STATE_DIR"]), want)
        check("pkg_deploy STATEDIR agrees", pkg_deploy._state_dir(), want)
        v = code.parent / f"v-{abs(hash(label)) % 10000}"
        v.mkdir()
        pkg_layout.link_state(v, pkg_layout.state_dir(DATA))
        selfupdate._remember_version(v, 20261012)
        check("the state link points at it", Path(os.path.realpath(v / "state")), Path(os.path.realpath(want)))
        check("boot line", boot_version_line(), "v20261012")

    print("[.env changed after the link was made: the link is made again]")
    env("")
    v = code.parent / "v-relink"
    v.mkdir()
    pkg_layout.link_state(v, pkg_layout.state_dir(DATA))
    check("first: <data>/state", Path(os.path.realpath(v / "state")), Path(os.path.realpath(DATA / "state")))
    env("ARK_STATE_DIR=./ark-state\n")
    pkg_layout.link_state(v, pkg_layout.state_dir(DATA))
    check("then: <data>/ark-state", Path(os.path.realpath(v / "state")), Path(os.path.realpath(DATA / "ark-state")))
    selfupdate._remember_version(v, 20261013)
    check("boot line after the change", boot_version_line(), "v20261013")
    check("the old folder's data is still there (state.db, the only state store since M6)",
          (DATA / "state" / "state.db").exists(), True)

    print("\n[清单-1108 A-07: a crash of the main flow goes where the watchdog reads start errors]")
    crash = TMP / "crash"
    crash.mkdir()
    app_main._record_crash("Traceback (most recent call last):\nRuntimeError: boom", data=crash)
    app_main._record_crash("Traceback (most recent call last):\nRuntimeError: again", data=crash)
    got = (crash / app_main.START_ERROR).read_text(encoding="utf-8")
    check("both crashes, newest last, with the version folder",
          (got.count("app_main.py run"), got.rstrip().endswith("RuntimeError: again"), f"({app_main.HERE.name})" in got),
          (2, True, True))
    check("the same file the watchdog reads", app_main.START_ERROR, "start-error.txt")
    (crash / app_main.START_ERROR).write_text("x" * app_main.START_ERROR_MAX, encoding="utf-8")
    app_main._record_crash("RuntimeError: last", data=crash)
    check("kept to the newest START_ERROR_MAX characters",
          len((crash / app_main.START_ERROR).read_text(encoding="utf-8")), app_main.START_ERROR_MAX)
    app_main._record_crash("RuntimeError: nowhere", data=crash / "missing" / "dir")
    check("a folder that is not there: nothing raised", (crash / "missing").exists(), False)


def _part_pkg_switch_failed_announce():
    """A switch to the new version folder that fails says 「更新没生效」, not 「中继已更新」."""
    import logging
    TMP, DATA = _data_home()
    import pkg_layout
    from ark_relay.features import selfupdate
    app = TMP / "app"
    here = _running(pkg_layout, app, "100", DATA)
    selfupdate._remember_announced(here, 100)     # v100 was announced when it landed

    def landed_round(root: Path) -> list[str]:
        # What selfupdate.check does on a round that lands (selfupdate.py, end of check).
        selfupdate._remember_version(root, 200)
        selfupdate._clear_failure(root)
        selfupdate._record_announcement(root, {"version": 200, "previous": 100, "files": ["x.py"]})
        return ["x.py"]

    print("switch raises after check landed")
    real_replace = os.replace

    def folder_in_use(a, b):
        if str(a).endswith(pkg_layout.STAGING):
            raise PermissionError(5, "Access is denied (folder in use)")
        return real_replace(a, b)

    with mock.patch.object(os, "replace", folder_in_use):
        check("update raised (PermissionError)", bool(_raised(pkg_layout.update, here, landed_round, exc=PermissionError)), True)
    check("still running folder 100", pkg_layout.current(app), "100")
    check("staging copy dropped", (app / "versions" / pkg_layout.STAGING).exists(), False)
    check("record names the folder in use", selfupdate._applied_version(here), 100)
    check("no 「中继已更新」 for code that is not running", selfupdate.pending_announcement(here), None)
    fail = selfupdate.take_failure(here) or {}
    check("「更新没生效」 recorded: remote, local, files, a reason",
          (fail.get("remote"), fail.get("local"), fail.get("files"), bool(fail.get("reason"))), (200, 100, ["x.py"], True))

    print("power cut between check and the switch")
    # The interrupted round's note survives in the shared state; the next start runs
    # record_running_version on the old folder before anything announces.
    landed_round(here)
    pkg_layout.record_running_version(here)
    check("record back on the folder in use", selfupdate._applied_version(here), 100)
    check("note for v200 dropped at the next start", selfupdate.pending_announcement(here), None)

    print("a note for the folder in use stays (first boot after a real switch)")
    new = app / "versions" / "200"
    new.mkdir()
    (new / "app_main.py").write_text("# v200\n", encoding="utf-8")
    pkg_layout.link_state(new, pkg_layout.state_dir(DATA))
    (app / "current.txt").write_text("200\n", encoding="ascii")
    landed_round(new)
    pkg_layout.record_running_version(new)
    note = selfupdate.pending_announcement(new) or {}
    check("note for v200 announced by v200", (note.get("version"), note.get("files")), (200, ["x.py"]))

    import app_main
    from ark_relay.features import errwatch
    LOG = logging.getLogger("ark.test_pkg")
    restarts = []

    def packaged(changed, restart=restarts.append, stopping=False):
        """app_main._packaged_selfupdate with update answering `changed` and restart_soon `restart`."""
        with mock.patch.multiple(pkg_layout, update=lambda _here, _check: changed, restart_soon=restart,
                                 app_root=lambda _here: app), \
                (mock.patch.object(errwatch, "going_down", lambda: True) if stopping else contextlib.nullcontext()):
            return app_main._packaged_selfupdate(LOG)

    print("restart_soon raises after current.txt was switched")
    check("process exits so the watchdog starts the switched folder",
          packaged(["x.py"], mock.Mock(side_effect=OSError(2, "pythonw.exe not found"))), True)
    print("told to stop during the update: switched, exits, no restart behind the stop (audit 11-08 A-23)")
    check("stopping: exits, restart_soon not called", (packaged(["x.py"], stopping=True), restarts), (True, []))
    check("not stopping: restarts as before", (packaged(["x.py"]), restarts), (True, [app]))
    print("an update that changes nothing still continues the boot")
    check("nothing changed: boot continues", packaged([]), False)


def _part_pkg_switch_flushed():
    """The new version folder is on disk before current.txt names it; a deploy with nothing to
    change leaves the recorded code version on the folder in use."""
    TMP, DATA = _data_home()
    import pkg_layout
    from ark_relay.features import selfupdate
    app = TMP / "app"
    here = _running(pkg_layout, app, "100", DATA)
    (here / "ark_relay" / "core").mkdir(parents=True)
    (here / "ark_relay" / "core" / "x.py").write_text("X = 1\n", encoding="utf-8")
    (DATA / "state" / "shared.txt").write_text("data folder, not the code\n", encoding="utf-8")

    def landed_round(root: Path) -> list[str]:
        (root / "ark_relay" / "core" / "x.py").write_text("X = 2\n", encoding="utf-8")
        (root / "ark_relay" / "core" / "new.py").write_text("N = 1\n", encoding="utf-8")
        selfupdate._remember_version(root, 200)
        return ["ark_relay/core/x.py", "ark_relay/core/new.py"]

    synced: set[int] = set()
    at_switch: set[int] = set()
    real_fsync, real_set_current = os.fsync, pkg_layout._set_current

    def recording_fsync(fd):
        synced.add(os.fstat(fd).st_ino)
        return real_fsync(fd)

    def snapshot_set_current(a, name):
        at_switch.update(synced)
        return real_set_current(a, name)

    with mock.patch.object(os, "fsync", recording_fsync), mock.patch.object(pkg_layout, "_set_current", snapshot_set_current):
        got = pkg_layout.update(here, landed_round)
    new = app / "versions" / "200"
    check("switched to the new folder", (pkg_layout.current(app), len(got)), ("200", 2))
    code_files = sorted(p for p in new.rglob("*") if p.is_file() and "state" not in p.relative_to(new).parts)
    check("the new folder has its code files", [p.relative_to(new).as_posix() for p in code_files],
          ["app_main.py", "ark_relay/core/new.py", "ark_relay/core/x.py"])
    check("every code file fsynced before current.txt was written",
          [p.relative_to(new).as_posix() for p in code_files if p.stat().st_ino not in at_switch], [])
    if os.name != "nt":
        dirs = [new, new / "ark_relay", new / "ark_relay" / "core"]
        check("its folders fsynced before current.txt was written",
              [str(d.relative_to(app)) for d in dirs if d.stat().st_ino not in at_switch], [])
    check("the shared state behind the junction is not walked",
          (DATA / "state" / "shared.txt").stat().st_ino in at_switch, False)

    print("[a file that cannot be opened for the flush is skipped, the rest still flushed]")
    held = tmpdir() / "v"
    (held / "sub").mkdir(parents=True)
    (held / "a.py").write_text("a", encoding="utf-8")
    (held / "sub" / "b.py").write_text("b", encoding="utf-8")
    opened: list = []

    def picky_open(path, mode="r", *a, **k):
        if Path(path).name == "a.py":
            raise PermissionError(13, "held by a scanner")
        opened.append(Path(path).name)
        return open(path, mode, *a, **k)

    with mock.patch.object(pkg_layout, "open", picky_open, create=True):
        check("one held file does not stop the flush (no error)", bool(_raised(pkg_layout._flush_tree, held, exc=OSError)), False)
    check("the other file is still flushed", opened, ["b.py"])

    print("[a deploy with nothing to change leaves the recorded code version on the folder in use]")
    TMP, DATA = _data_home()
    app = TMP / "app"
    here = _running(pkg_layout, app, "5", DATA)
    check("record starts on the running folder", selfupdate._applied_version(here), 5)

    def check_nothing_to_change(root: Path) -> list[str]:
        # What selfupdate.check does for a newer manifest whose files all match:
        # nothing staged, the manifest's version recorded, [] returned.
        selfupdate._remember_version(root, 7)
        return []

    check("update returns nothing", pkg_layout.update(here, check_nothing_to_change), [])
    check("still running folder 5", pkg_layout.current(app), "5")
    check("staging copy dropped", (app / "versions" / pkg_layout.STAGING).exists(), False)
    check("record names the folder in use, not v7", selfupdate._applied_version(here), 5)


def _part_pkg_watchdog_update():
    """A relay deploy updates the watchdog service's file when it changed (no setup.exe)."""
    import hashlib
    import time
    import types
    sys.path.insert(0, str(RELAY))
    import watchdog_guard as G
    pd = _load("pkg_deploy", ROOT / "scripts/windows/pkg_deploy.py")

    def sha(text: str) -> str:
        return hashlib.sha1(text.encode()).hexdigest()

    class FakeService:
        """Records each call; `fail` names the step that returns a reason - once (the same
    step on the previous file works), or every time with `always`."""

        def __init__(self, app: Path, kind="AUTO", fail="", running=True, always=False):
            self.dst = app / "watchdog" / "ark_watchdog.py"
            self.kind, self.fail, self.is_running, self.always = kind, fail, running, always
            self.calls = []

        def _fails(self, step):
            if self.fail != step:
                return False
            if not self.always:
                self.fail = ""
            return True

        def start_type(self):
            self.calls.append("start_type")
            return self.kind

        def install(self, script):
            # What the file holds when install runs proves the copy came first.
            self.calls.append(("install", Path(script).read_text(encoding="utf-8")))
            return "exit 1" if self._fails("install") else ""

        def stop(self):
            self.calls.append("stop")
            return "stuck" if self._fails("stop") else ""

        def start(self):
            self.calls.append(("start", self.dst.read_text(encoding="utf-8")))
            return "stopped again during its start" if self._fails("start") else ""

        def running(self):
            self.calls.append("running")
            return self.is_running

    def run(installed="OLD", sent="NEW", want="NEW", **svc_kw):
        """update_watchdog on a temp {app} holding `installed`, `sent` staged, `want`'s sha1 asked:
    (exit, lines printed, the service's calls, the installed file afterwards, app)."""
        td = tmpdir()
        app = td / "ArkRelay"
        (app / "watchdog").mkdir(parents=True)
        (app / "watchdog" / "ark_watchdog.py").write_text(installed, encoding="utf-8")
        staged = td / "ark-watchdog-new.py"
        staged.write_text(sent, encoding="utf-8")
        svc = FakeService(app, **svc_kw)
        rc, out = _quiet(pd.update_watchdog, app, sha(want), staged, svc)
        return rc, out, svc.calls, (app / "watchdog" / "ark_watchdog.py").read_text(encoding="utf-8"), app

    print("[update_watchdog: the same file = nothing at all]")
    rc, out, calls, _, _ = run("SAME", "SAME", "SAME")
    check("exit 0, no service call, says unchanged", (rc, calls, out), (0, [], ["WATCHDOG=unchanged"]))

    print("[update_watchdog: changed = copy, install, restart (stop, start), verify]")
    rc, out, calls, now, app = run()
    check("exit 0", rc, 0)
    check("calls in order, install and start already on the new file", calls,
          ["start_type", ("install", "NEW"), "stop", ("start", "NEW"), "running"])
    check("steps printed in order", [x for x in out if x.startswith("WATCHDOG")],
          ["WATCHDOG_STEP copy", "WATCHDOG_STEP install", "WATCHDOG_STEP stop",
           "WATCHDOG_STEP start", "WATCHDOG_STEP verify", "WATCHDOG=updated"])
    check("installed file is the new one", now, "NEW")
    check("no .new left behind", (app / "watchdog" / "ark_watchdog.py.new").exists(), False)
    check("no .prev left behind once it runs on the new file (wave2 P0-13)",
          (app / "watchdog" / "ark_watchdog.py.prev").exists(), False)

    print("[update_watchdog: nothing changed when it must not]")
    rc, out, calls, now, _ = run(kind="DISABLED")
    check("disabled (a revert): exit 0, said so", (rc, out), (0, ["WATCHDOG=disabled"]))
    check("disabled: not installed (that would switch it back to automatic), not started", calls, ["start_type"])
    check("disabled: file untouched", now, "OLD")
    rc, out, calls, now, _ = run(kind="MISSING")
    check("not installed: exit 1, loud", (rc, out[-1].startswith("WATCHDOG_FAIL")), (1, True))
    check("not installed: file untouched", now, "OLD")
    rc, out, calls, now, _ = run(sent="NEW, cut sho", want="NEW, cut short")
    check("file sent does not match its sha1: exit 1, no service call", (rc, calls), (1, []))
    check("bad transfer: file untouched", now, "OLD")

    print("[update_watchdog: a failed step puts the previous file back, registers it again and starts it]")
    for step, want_calls in (
            ("install", ["start_type", ("install", "NEW"), ("install", "OLD"), "stop", ("start", "OLD")]),
            ("stop", ["start_type", ("install", "NEW"), "stop", ("install", "OLD"), "stop", ("start", "OLD")]),
            ("start", ["start_type", ("install", "NEW"), "stop", ("start", "NEW"), ("install", "OLD"), "stop",
                       ("start", "OLD")])):
        rc, out, calls, now, _ = run(fail=step)
        check(f"{step} fails: exit 1", rc, 1)
        check(f"{step} fails: says which step", any(x.startswith(f"WATCHDOG_FAIL {step}:") for x in out), True)
        check(f"{step} fails: calls", calls, want_calls)
        check(f"{step} fails: previous file back", now, "OLD")
        check(f"{step} fails: says it runs on the previous file", out[-1], "WATCHDOG_RESTORED running on the previous file")
        check(f"{step} fails: never says updated", "WATCHDOG=updated" in out, False)
    rc, out, *_ = run(running=False)
    check("not RUNNING at the verify: exit 1, verify named", (rc, any(x.startswith("WATCHDOG_FAIL verify:") for x in out)), (1, True))
    print("[update_watchdog: a way back that fails too says NOT back, and still tries every step]")
    rc, out, calls, *_ = run(fail="install", always=True)
    check("install fails every time: exit 1, NOT back named with the step",
          (rc, out[-1]), (1, "WATCHDOG_RESTORED NOT back: install: exit 1"))
    check("... the stop and the start on the previous file still tried", calls[-2:], ["stop", ("start", "OLD")])

    print("[WinService.stop / start: the stop marker, and the relay's guard meanwhile]")

    class PyWinError(Exception):
        def __init__(self, winerror, strerror=""):
            super().__init__(winerror, strerror)
            self.winerror, self.strerror = winerror, strerror

    RUNNING, STOPPED = 4, 1
    service = {"state": RUNNING}
    events = []

    def _stop(name):
        events.append(("StopService", pd.WATCHDOG_MARKER.exists()))
        service["state"] = STOPPED

    def _start(name):
        events.append(("StartService", pd.WATCHDOG_MARKER.exists()))
        service["state"] = RUNNING

    fake = {
        "pywintypes": types.SimpleNamespace(error=PyWinError),
        "win32service": types.SimpleNamespace(SERVICE_RUNNING=RUNNING, SERVICE_STOPPED=STOPPED),
        "win32serviceutil": types.SimpleNamespace(QueryServiceStatus=lambda name: (0x10, service["state"], 0, 0, 0, 0, 0),
                                                  StopService=_stop, StartService=_start),
    }
    clock = [1000.0]
    td = tmpdir()
    with mock.patch.dict(sys.modules, fake), mock.patch.object(pd, "WATCHDOG_MARKER", td / "watchdog-stopped.txt"), \
            mock.patch.object(pd.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)), \
            mock.patch.object(pd.time, "monotonic", lambda: clock[0]):
        ws = pd.WinService(td)
        check("stop returns ''", ws.stop(), "")
        check("marker written before StopService", events, [("StopService", True)])
        # The relay's guard looking now: stopped, automatic, marker from this boot.
        guard = G.Guard(lambda: ("STOPPED", "AUTO"), lambda: events.append("GUARD_START") or "",
                        lambda: G.marker_this_boot(pd.WATCHDOG_MARKER, time.time() - 3600))
        check("the guard reads it as stopped on purpose", guard.tick(), "stopped on purpose")
        check("the guard did not start it", "GUARD_START" in events, False)
        check("start returns '' once RUNNING steady", ws.start(), "")
        check("marker deleted before StartService", events[-1], ("StartService", False))
        check("no marker left (the guard covers any later stop)", pd.WATCHDOG_MARKER.exists(), False)
        check("verify", ws.running(), True)

    print("[deploy-pkg.sh step 5.3, run in bash with scp and pkg_py stood in]")
    pkg_sh = (ROOT / "scripts/mac/lib/deploy-pkg.sh").read_text(encoding="utf-8")
    block = pkg_sh[pkg_sh.index("# >>> watchdog step"):pkg_sh.index("# <<< watchdog step")]
    sha_fn = next(x for x in pkg_sh.splitlines() if x.startswith("pkg_sha1() "))
    src_sha = hashlib.sha1((ROOT / "packaging/watchdog/ark_watchdog.py").read_bytes()).hexdigest()

    def bash_step(installed_sha: str, machine_out: str, scp_rc: int = 0):
        calls = tmpdir() / "calls"
        rc, out = _bash(f"""WD_SRC="$HERE/../packaging/watchdog/ark_watchdog.py"
WD_STAGED='C:\\Users\\Administrator\\ark-watchdog-new.py'
{sha_fn}
scp() {{ echo "scp $*" >>{str(calls)!r}; return {scp_rc}; }}
pkg_py() {{ echo "pkg_py $*" >>{str(calls)!r}; printf '%s\\n' "$MACHINE_OUT"; }}
{block}
pkg_watchdog_step "$1"
echo "FAIL_WHY=$WATCHDOG_FAIL_WHY"
""", installed_sha, MACHINE_OUT=machine_out, LC_ALL="en_US.UTF-8")
        return rc, out, calls.read_text().splitlines() if calls.exists() else []

    if ON_MAC_LIKE:
        rc, out, calls = bash_step(src_sha, "WATCHDOG=updated")
        check("unchanged: bash exit 0, no scp, no machine command, one line, then no failure",
              (rc, calls, len(out), out[-1]), (0, [], 2, "FAIL_WHY="))
        rc, out, calls = bash_step("0" * 40, "WATCHDOG_STEP copy\nWATCHDOG_STEP install\nWATCHDOG_STEP stop\n"
                                             "WATCHDOG_STEP start\nWATCHDOG_STEP verify\nWATCHDOG=updated")
        check("changed: scp the file, then pkg_deploy.py watchdog with its sha1 and the staged path",
              [c.split()[0] for c in calls], ["scp", "pkg_py"])
        check("changed: the scp sends packaging/watchdog/ark_watchdog.py",
              "packaging/watchdog/ark_watchdog.py Administrator@host:C:/Users/Administrator/ark-watchdog-new.py" in calls[0], True)
        check("changed: machine command", calls[1],
              f"pkg_py C:\\Users\\Administrator\\ark-pkg-deploy.py watchdog C:\\Program Files\\ArkRelay {src_sha} "
              "C:\\Users\\Administrator\\ark-watchdog-new.py")
        check("changed: no failure", out[-1], "FAIL_WHY=")
        check("changed: steps shown", sum(x.strip().startswith("WATCHDOG_STEP") for x in out), 5)
        rc, out, calls = bash_step("0" * 40, "WATCHDOG_STEP copy\nWATCHDOG_FAIL start: stopped again during its start\n"
                                             "WATCHDOG_RESTORED running on the previous file")
        check("machine failure: bash still exit 0 (the relay is live; deploy-relay.sh reports it)", rc, 0)
        check("machine failure: WATCHDOG_FAIL_WHY names it and the restore",
              ("stopped again during its start" in out[-1], "running on the previous file" in out[-1]), (True, True))
        rc, out, calls = bash_step("0" * 40, "")
        check("no answer from the machine: a failure too", out[-1].startswith("FAIL_WHY=") and len(out[-1]) > len("FAIL_WHY="), True)
        rc, out, calls = bash_step("0" * 40, "WATCHDOG=updated", scp_rc=1)
        check("scp failed: no machine command, a failure", ([c.split()[0] for c in calls], len(out[-1]) > len("FAIL_WHY=")),
              (["scp"], True))
        rc, out, calls = bash_step("", "WATCHDOG=updated")
        check("no WATCHDOG_SHA from info (old machine script): treated as changed", [c.split()[0] for c in calls],
              ["scp", "pkg_py"])
    else:
        print('  (skipped on Windows: see ON_MAC_LIKE)')

    print("[where the step sits]")
    p = {k: pkg_sh.find(k) for k in ("WD_SHA=$(sed -n 's/^WATCHDOG_SHA=//p' <<<\"$INFO\")", "grep -q '^WATCH_OK' \"$WATCH_OUT\"",
                                     "\n  exit 13\nfi", "\npkg_watchdog_step \"$WD_SHA\"\n", "\nCHANGED=\"\"\n")}
    check("deploy-pkg.sh: every anchor there", [k for k, v in p.items() if v < 0], [])
    order = list(p.values())
    check("deploy-pkg.sh: sha read from info, after the watch and the rollback exits, before the hand-over",
          order == sorted(order), True)
    check("deploy-pkg.sh: the staged file is deleted on exit", "del $WD_STAGED" in pkg_sh, True)
    sh = (ROOT / "scripts/mac/deploy-relay.sh").read_text(encoding="utf-8")
    q = {k: sh.find(k) for k in ('\nWATCHDOG_FAIL_WHY=""\n', 'lib/deploy-pkg.sh"', "grep -q '^SMOKE_OK$'", 'publish-cos.py"',
                                 'if [ -n "$WATCHDOG_FAIL_WHY" ]; then\n  echo "❌❌ 中继已上线', 'echo "✅ 部署完成',
                                 "push -q origin HEAD:refs/heads/main", "lib/ff-toplevel.sh",
                                 'if [ "$COS_OK" != 1 ] && [ -z "$WATCHDOG_FAIL_WHY" ]; then', "\n  exit 15\nfi",
                                 'echo "❌❌ 再说一遍：$WATCHDOG_FAIL_WHY"', "\n  exit 14\nfi")}
    check("deploy-relay.sh: every anchor there", [k for k, v in q.items() if v < 0], [])
    order = list(q.values())
    check("deploy-relay.sh: set for both layouts first; reported after the smoke and COS; a COS miss exits 15 before; exit 14 last",
          order == sorted(order), True)
    check("deploy-relay.sh: the clean-up of the watchdog step also says when COS was missed too",
          '[ "$COS_OK" = 1 ] || echo "❌❌ 另外 COS 也没推上' in sh, True)
    check("deploy-relay.sh: exit 14 is the last command", sh.rstrip().endswith("exit 14\nfi"), True)


def _part_stop_denied():
    """app_main.stop(): a stop event this account may not set ends the task at once; and
    service.py's stop event is manual-reset."""
    sys.path.insert(0, str(RELAY))
    import app_main

    class Relay:
        """A fake relay: `answers` is what each ask() gets; it exits `exit_after` s after a
    stop that reached it (asked or the task ended)."""

        def __init__(self, answers, exit_after=3.0):
            self.t = 0.0
            self.answers = list(answers)
            self.exit_after = exit_after
            self.stop_at = None
            self.asks = 0
            self.ended_at = None

        def clock(self):
            return self.t

        def sleep(self, s):
            self.t += s

        def running(self):
            return self.stop_at is None or self.t < self.stop_at + self.exit_after

        def ask(self):
            self.asks += 1
            got = self.answers.pop(0) if self.answers else self.answers_last
            self.answers_last = got
            if got == "asked":
                self.stop_at = self.t
            return got

        def end_task(self):
            self.ended_at = self.t
            self.stop_at = self.t

    def stop(r, **kw):
        return app_main._stop(r.running, r.ask, r.end_task, sleep=r.sleep, clock=r.clock, **kw)

    print("[access denied: the task is ended at once, no 40 s wait]")
    r = Relay(["denied"], exit_after=1.0)
    check("result, task ended at the first ask, done in seconds, asked once",
          (stop(r), r.ended_at, r.t <= 3.0, r.asks), (0, 0.0, True, 1))
    print("[event not made yet (relay starting): asked again, no task end]")
    r = Relay(["not yet", "not yet", "asked"])
    check("result, no task end, asks", (stop(r), r.ended_at, r.asks), (0, None, 3))
    print("[normal stop]")
    r = Relay(["asked"])
    check("result, no task end", (stop(r), r.ended_at), (0, None))

    print("[access denied and the task end does not take: 1 after STOP_WAIT_S, one end only]")
    r = Relay(["denied"], exit_after=10_000)
    ends = []
    r.end_task = lambda: ends.append(r.t)
    check("result, task ended once", (stop(r), len(ends)), (1, 1))
    check("gave up at STOP_WAIT_S", app_main.STOP_WAIT_S <= r.t <= app_main.STOP_WAIT_S + 1, True)

    print("[not running at all]")
    r = Relay([], exit_after=0)
    r.stop_at = -1.0
    check("result, never asked", (stop(r), r.asks), (0, 0))

    print("[the hard end is written to the relay's log first (review round 9 #25)]")
    order = []
    r = Relay(["denied"], exit_after=1.0)
    real_end = r.end_task
    r.end_task = lambda: (order.append("end"), real_end())
    stop(r, note=lambda msg: order.append(("note", msg)))
    check("note before the end", [o if o == "end" else o[0] for o in order], ["note", "end"])
    check("note names the task and the account", app_main.MAIN_TASK in order[0][1] and "账号" in order[0][1], True)

    log = tmpdir() / "relay.log"
    log.write_text("10-11 08:00:00 INFO    ark.app  earlier line\n", encoding="utf-8")
    os.environ["ARK_LOG_FILE"] = str(log)
    app_main._log_line("停止请求被拒：测试")
    lines = log.read_text(encoding="utf-8").splitlines()
    check("earlier line kept", lines[0].endswith("earlier line"), True)
    check("one line added", len(lines), 2)
    check("relay's format, WARNING", " WARNING ark.app.stop  停止请求被拒：测试" in lines[1], True)

    print("[service.py: the stop event is manual-reset (CreateEvent's second argument 1)]")
    text = (RELAY / "service.py").read_text(encoding="utf-8")
    # 只盯 stop_event；proc_evt（进程退出）只有主循环一个消费者，自动复位是对的。
    check("stop_event 的 CreateEvent 第二个参数",
          re.findall(r"self\.stop_event\s*=\s*win32event\.CreateEvent\(None,\s*(\d)\s*,", text), ["1"])
    run = text[text.index("def SvcDoRun"):text.index("\n    def ", text.index("def SvcDoRun") + 10)]
    check("SvcDoRun 以 ReportServiceStatus(STOPPED) + os._exit 收尾",
          ("ReportServiceStatus(win32service.SERVICE_STOPPED)" in run, run.rstrip().endswith("os._exit(0)")), (True, True))


def _part_stop_push_errwatch_budget():
    """stop-push's errwatch: the relay's power-off probe, and the whole run inside the watchdog's time.
    """
    import logging
    import threading
    import time
    from datetime import datetime, timedelta
    sys.path.insert(0, str(RELAY))

    DATA = tmpdir()
    (DATA / "state").mkdir()
    os.environ.update(ARK_HOME=str(DATA), ARK_PHONE_TOPIC="arktest-topic", ARK_PHONE_PIN="1234",
                      SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="")
    for _k in ("ARK_LOG_FILE", "ARK_STATE_DIR", "ARK_AUTOMAS_DIR"):
        os.environ.pop(_k, None)

    import app_main
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch
    from ark_relay.features import phone
    from ark_relay.features import shutdown
    STOP_PUSH_LOG = "ark.app.stop_push"   # app_main's logger for the watchdog's stop push

    class Eng:
        def __init__(self, state_dir):
            self.state = State(state_dir)

    STATE = app_main._relay_env()      # what stop_push and its Config() use
    record = getattr(shutdown, "_record_poweroff", lambda eng, at: None)
    recorded = getattr(shutdown, "relay_poweroff_recorded", lambda sd, now=None: False)
    now = datetime.now(tz=SERVER_TZ)

    print("[1. the relay's own power-off, seen from stop-push's process]")
    eng = Eng(STATE)
    record(eng, now - timedelta(minutes=1))
    check("recorded a minute ago: the relay's own power-off", recorded(STATE, now), True)
    check(f"recorded {shutdown.ISSUED_STUCK_MIN} min ago: stale, not ours any more",
          recorded(STATE, now + timedelta(minutes=shutdown.ISSUED_STUCK_MIN)), False)
    app_main._stop_push_errwatch(Config())
    check("stop-push's errwatch asks it: relay_shutdown_issued() is true", errwatch.relay_shutdown_issued(), True)
    record(eng, None)
    check("countdown cancelled: not the relay's power-off", errwatch.relay_shutdown_issued(), False)
    check("nothing recorded at all: not ours", recorded(DATA / "elsewhere", now), False)

    print("[2. the whole stop-push path inside the watchdog's time]")
    src = (RELAY.parent / "packaging" / "watchdog" / "ark_watchdog.py").read_text(encoding="utf-8")
    PUSH_TIMEOUT_S = int(re.search(r"^PUSH_TIMEOUT_S\s*=\s*(\d+)", src, re.M).group(1))
    release = threading.Event()

    class Hang:
        """The group never answers: errwatch's push is in flight for the whole drain."""
        _state_dir = STATE

        def send(self, *a, **k):
            release.wait(120)
            return []

        def __getattr__(self, name):
            return lambda *a, **k: []

    h = errwatch._handler[0]
    h._notifier = Hang()
    logging.getLogger(STOP_PUSH_LOG).warning("a WARNING the group does not acknowledge")
    phone.state_cos = lambda cfg: object()
    phone.send_state = lambda box, cfg, why, log: release.wait(120) or (False, "")   # the send hangs
    WAIT = 0.5
    t0 = time.monotonic()
    code = app_main.stop_push(wait_s=WAIT)
    took = time.monotonic() - t0
    around = took - WAIT
    check("the send ran out its time: exit code 1", code, 1)
    check(f"the drain is in it ({around:.2f} s around the send, drain default 3 s)", around >= 2.5, True)
    t1 = time.monotonic()
    # A fresh interpreter importing what stop_push imports (this process has them loaded already).
    subprocess.run([sys.executable, "-c", "import app_main, ark_relay.__main__, ark_relay.core.notify, "
                    "ark_relay.core.statestore, ark_relay.features.errwatch, ark_relay.features.phone, "
                    "ark_relay.features.shutdown"], cwd=RELAY, check=True, capture_output=True)
    start = time.monotonic() - t1
    total = app_main.STOP_PUSH_WAIT_S + around + start
    check(f"{app_main.STOP_PUSH_WAIT_S} s send + {around:.2f} s drain and the rest + {start:.2f} s start"
          f" = {total:.1f} s < the watchdog's {PUSH_TIMEOUT_S} s", total < PUSH_TIMEOUT_S, True)
    release.set()


def _part_switch():
    """packaging/switch.py: an upgrade that is cancelled after it stopped the relay starts the
    previous version again; stop() - before an upgrade, at uninstall and at revert - ends the
    update's restart helper before it stops the relay; run() decodes Windows tools' output in the
    console code page, not UTF-8; an uninstall that fails part way still does every other step
    and says what is left."""
    import fnmatch
    sys.path.insert(0, str(RELAY))
    sys.path.insert(0, str(ROOT / "packaging"))
    import legacy
    import pkg_layout
    import switch

    def resume_in(app: Path, current: str, *, watchdog_rc=0):
        """switch.resume(current) with APP = app and nothing run; the steps taken and its code."""
        steps = []
        with mock.patch.multiple(switch, APP=app, run=lambda *cmd: steps.append(" ".join(map(str, cmd))) or 0,
                                 start_watchdog=lambda: steps.append("start_watchdog") or watchdog_rc):
            rc = switch.resume(current)
        return steps, rc

    def make_app(current: str, folders: list[str]) -> Path:
        app = tmpdir() / "ArkRelay"
        for name in folders:
            (app / "versions" / name).mkdir(parents=True)
            (app / "versions" / name / "app_main.py").write_text("", encoding="ascii")
        app.mkdir(exist_ok=True)
        (app / "current.txt").write_text(current + "\r\n", encoding="ascii")
        return app

    BOTH = ["start_watchdog", f"schtasks.exe /run /tn {switch.TASK_PATH}{switch.TASK_NAME}"]
    ANY = mock.ANY      # not asserted for that case
    # label, current.txt, complete folders, an incomplete 1300, the name resume gets, watchdog's exit;
    # want: current.txt after, the steps, resume's exit
    for label, current, folders, partial, name, wd_rc, want in (
            ("cancelled before current.txt was copied: start what is there", "1300", ["1300"], False, "1300", 0,
             ("1300", BOTH, 0)),
            ("cancelled after current.txt was copied, new folder rolled back: back on the version that ran",
             "1310", ["1300"], False, "1300", 0, ("1300", BOTH, ANY)),
            ("cancelled after current.txt was copied, new folder still there: back on the version that ran",
             "1310", ["1300", "1310"], False, "1300", 0, ("1300", ANY, ANY)),
            ("the previous folder is not complete: current.txt left alone, still started",
             "1310", ["1310"], True, "1300", 0, ("1310", BOTH, ANY)),
            ("no name from the installer (no current.txt before): left alone", "1310", ["1310"], False, "", 0,
             ("1310", ANY, ANY)),
            ("watchdog did not come up: the task still runs, exit says so", "1300", ["1300"], False, "1300", 1,
             (ANY, BOTH, 1))):
        print(f"[{label}]")
        app = make_app(current, folders)
        if partial:
            (app / "versions" / "1300").mkdir()
        steps, rc = resume_in(app, name, watchdog_rc=wd_rc)
        check("current.txt, steps, exit", ((app / "current.txt").read_text(encoding="ascii").strip(), steps, rc), want)
        check("no temp file left", (app / "current.txt.tmp").exists(), False)

    print("[switch.py's CLI]")
    src = (ROOT / "packaging" / "switch.py").read_text(encoding="utf-8")
    check("switch.py dispatches resume with --current=", 'args[:1] == ["resume"]' in src and '"--current="' in src, True)

    print("[the installer: DeinitializeSetup resumes only between stop and the switch-over]")
    iss = _iss()
    code = iss.split("[Code]", 1)[1]
    prep, step, deinit = _iss_proc(code, "PrepareToInstall"), _iss_proc(code, "CurStepChanged"), _iss_proc(code, "DeinitializeSetup")
    check("PrepareToInstall sets the flag before switch.py stop",
          0 <= prep.find("StoppedForUpgrade := True") < prep.find("stop',"), True)
    check("ssPostInstall clears it before switch.py install",
          0 <= step.find("StoppedForUpgrade := False") < step.find("RunSwitch(Args)"), True)
    check("DeinitializeSetup exists and is guarded by the flag", "if not StoppedForUpgrade then" in deinit, True)
    check("DeinitializeSetup runs switch.py resume with the old current.txt",
          "RunSwitch('resume \"--current=' + OldCurrent + '\"')" in deinit, True)
    files = iss.split("[Files]", 1)[1].split("\n[", 1)[0]
    check("switch.py and legacy.py are copied before everything else",
          re.findall(r'^Source: "([^"]+)"', files, re.M)[:2], ["legacy.py", "switch.py"])

    print("[switch.run]")
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, "", ""

    with mock.patch.object(switch.subprocess, "run", lambda cmd, **kw: seen.update(kw) or Done()), \
            mock.patch.object(switch.subprocess, "CREATE_NO_WINDOW", 0, create=True):
        switch.run("sc.exe", "config", "ArkRelayWatchdog", "start=", "auto")
    check("decodes in the console code page", seen.get("encoding"), "oem")
    check("never raises on a byte it cannot map", seen.get("errors"), "replace")
    sc_ok = "[SC] ChangeServiceConfig 成功".encode("cp936")
    check("the machine's bytes read back under cp936 (what oem is there)", sc_ok.decode("cp936"), "[SC] ChangeServiceConfig 成功")
    check("and were mojibake under UTF-8", "成功" in sc_ok.decode("utf-8", "replace"), False)

    def like(text: str, pattern: str) -> bool:
        """PowerShell -like: wildcards * ? [], case-insensitive."""
        return fnmatch.fnmatchcase(text.lower(), pattern.lower())

    print("[stop(): watchdog, then the helper, then the relay]")
    steps = []
    with mock.patch.multiple(switch, run=lambda *cmd: steps.append(("run", tuple(map(str, cmd)))) or 0,
                             stop_watchdog=lambda: steps.append(("watchdog",)) or 0,
                             end_relaunch_helpers=lambda: steps.append(("helper",)) or 0):
        switch.stop()

    def kind(step):
        if step[0] in ("watchdog", "helper"):
            return step[0]
        cmd = step[1]
        if cmd[-2:] == (str(switch.APP / "launch.py"), "stop"):
            return "relay"
        return "other: " + " ".join(cmd)

    check("order", [kind(s) for s in steps], ["watchdog", "helper", "relay"])

    import psutil
    terminated = []

    class _FakeProc:
        def __init__(self, pid, name, cmdline):
            self.pid = pid
            self.info = {"pid": pid, "name": name, "cmdline": cmdline}

        def terminate(self):
            terminated.append(self.pid)

        def kill(self):
            terminated.append(("kill", self.pid))

    PY_DIR = r"C:\Program Files\ArkRelay\runtime\python"
    LAUNCH = r"C:\Program Files\ArkRelay\launch.py"
    fake_procs = [_FakeProc(9001, "pythonw.exe", [PY_DIR + r"\pythonw.exe", LAUNCH, "relaunch"]),
                  _FakeProc(9002, "pythonw.exe", [PY_DIR + r"\pythonw.exe", LAUNCH]),
                  _FakeProc(9003, "python.exe", [PY_DIR + r"\python.exe", LAUNCH, "relaunch"])]
    with mock.patch.multiple(psutil, process_iter=lambda attrs=None: fake_procs,
                             wait_procs=lambda procs, timeout=None: (list(procs), [])):
        rc_h = switch.end_relaunch_helpers()
    check("end_relaunch_helpers ends only pythonw.exe matching HELPER_LIKE", (rc_h, terminated), (0, [9001]))

    print("[the match: the helper restart_soon starts, and nothing else]")
    calls = []
    pkg_layout.restart_soon(Path("C:/Program Files/ArkRelay"), popen=lambda cmd, creationflags=0: calls.append(cmd))
    check("restart_soon's helper matches", like(subprocess.list2cmdline(calls[0]), switch.HELPER_LIKE), True)
    check("same match as estop.sh",
          f"-like '{switch.HELPER_LIKE}'" in (ROOT / "scripts" / "mac" / "estop.sh").read_text(encoding="utf-8"), True)
    check("the relay itself (task \\ArkRelay\\main) does not match",
          like(subprocess.list2cmdline([PY_DIR + r"\pythonw.exe", LAUNCH]), switch.HELPER_LIKE), False)
    stop_line = subprocess.list2cmdline([str(switch.PY), str(switch.APP / "launch.py"), "stop"])
    check("launch.py stop does not match", like(stop_line, switch.HELPER_LIKE), False)

    print("[uninstall(): the task, then its \\ArkRelay\\ folder in Task Scheduler]")

    class FakeScheduler:
        """Schedule.Service as delete_task_folder uses it; `fail` makes DeleteFolder raise."""

        def __init__(self, fail=False):
            self.fail, self.calls = fail, []

        def GetFolder(self, path):  # noqa: N802
            self.calls.append(("GetFolder", path))
            return self

        def DeleteFolder(self, name, flags):  # noqa: N802
            self.calls.append(("DeleteFolder", name, flags))
            if self.fail:
                raise OSError("the folder still holds a task")

    steps = []
    sched = FakeScheduler()
    real_delete = switch.delete_task_folder
    with mock.patch.multiple(switch, stop=lambda: steps.append("stop") or 0, _handover_rollback=lambda: 0,
                             run=lambda *cmd: steps.append(" ".join(map(str, cmd[:2]))) or 0,
                             _mark_watchdog_stopped=lambda on: None,
                             delete_task_folder=lambda: steps.append("folder") or real_delete(connect=lambda: sched)), \
            mock.patch.object(switch.legacy, "remove", lambda: steps.append("legacy")):
        rc = switch.uninstall()
    check("uninstall exit", rc, 0)
    check("folder deleted after the task", steps.index("folder") > steps.index("schtasks.exe /delete"), True)
    check("the root folder deletes ArkRelay with flags 0", sched.calls, [("GetFolder", "\\"), ("DeleteFolder", "ArkRelay", 0)])
    check("a folder that cannot go does not fail the uninstall",
          switch.delete_task_folder(connect=lambda: FakeScheduler(fail=True)), False)

    def quiet(fn, *args):
        """fn's result with its prints swallowed; an exception becomes its name (a failed
    check, not a crash)."""
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                return fn(*args)
        except Exception as exc:  # noqa: BLE001
            return f"raised {type(exc).__name__}"

    def uninstall_in(tmp: Path, *, rollback_rc=0, raise_in=""):
        """switch.uninstall() with every Windows call faked; the steps taken, its code and
    the uninstall-left.txt text ('' = none)."""
        steps = []
        app = tmp / "ArkRelay"
        (app / "versions" / "1300").mkdir(parents=True, exist_ok=True)
        left_file = tmp / "uninstall-left.txt"

        def maybe_raise(name):
            steps.append(name)
            if name == raise_in:
                raise OSError(f"{name} is locked")

        def fake_run(*cmd):
            maybe_raise("watchdog remove" if "ark_watchdog.py" in " ".join(map(str, cmd)) else "task delete")
            return 0

        with mock.patch.multiple(switch, APP=app, stop=lambda: steps.append("stop") or 0,
                                 start=lambda: steps.append("start") or 0,
                                 _handover_rollback=lambda: steps.append("rollback") or rollback_rc, run=fake_run,
                                 delete_task_folder=lambda: maybe_raise("task folder") or True,
                                 _mark_watchdog_stopped=lambda on: maybe_raise("marker"), UNINSTALL_LEFT=left_file), \
                mock.patch.object(legacy, "remove", lambda: maybe_raise("legacy remove") or []):
            rc = quiet(switch.uninstall)
        return steps, rc, left_file.read_text(encoding="utf-8") if left_file.exists() else ""

    ALL = ["stop", "rollback", "watchdog remove", "marker", "task delete", "task folder", "legacy remove"]
    t = tmpdir()
    print("[everything works: exit 0, nothing listed]")
    check("every step, exit 0, no uninstall-left.txt", uninstall_in(t / "a"), (ALL, 0, ""))
    print("[AUTO-MAS not put back: nothing removed, relay started, exit 3]")
    steps, rc, left = uninstall_in(t / "b", rollback_rc=1)
    check("steps, exit 3", (steps, rc), (["stop", "rollback", "start"], 3))
    for broken in ("watchdog remove", "marker", "task delete", "task folder", "legacy remove"):
        print(f"[{broken} raises: every other step still runs, exit 7, listed]")
        steps, rc, left = uninstall_in(t / broken.replace(" ", "-"), raise_in=broken)
        check(f"{broken}: every step tried", steps, ALL)
        check(f"{broken}: exit 7 (not 0, not 3)", rc, 7)
        check(f"{broken}: listed in uninstall-left.txt", f"{broken} is locked" in left, True)

    def legacy_with(items, delete_path, run, task_names=lambda: [], service_exists=lambda name: False):
        """legacy.remove() with its Windows calls stood in."""
        with mock.patch.multiple(legacy, items=items, _delete_path=delete_path, _run=run, _task_names=task_names,
                                 service_exists=service_exists, TAKEOVER_RECORD=tmpdir() / "legacy-takeover.json"):
            return quiet(legacy.remove)

    print("[legacy.remove: one item that fails does not stop the rest]")
    deleted, runs = [], []

    def fake_delete(p):
        if "locked" in str(p):
            raise PermissionError(f"{p} in use")
        deleted.append(str(p))
        return []

    out = legacy_with(lambda: [
        {"kind": "file", "path": "C:\\locked.bat", "action": "remove"},
        {"kind": "file", "path": "C:\\free.bat", "action": "remove"},
        {"kind": "task", "name": "ark-old", "action": "remove"},
        {"kind": "service", "name": "ark-svc", "action": "takeover"},
        {"kind": "file", "path": "C:\\kept.txt", "action": "keep"},
    ], fake_delete, lambda *cmd: runs.append(" ".join(cmd)) or (5 if cmd[:2] == ("sc", "delete") else 0),
        lambda: ["ark-old"], lambda name: True)
    check("the items after the locked one still removed",
          (deleted, "schtasks /delete /tn ark-old /f" in runs), (["C:\\free.bat"], True))
    check("returns what was not removed (the locked file, the failed sc delete)",
          isinstance(out, list) and len(out) == 2 and "locked.bat" in out[0] and "ark-svc" in out[1], True)
    with mock.patch.object(legacy, "items", side_effect=ValueError("bad json")):
        out = quiet(legacy.remove)
    check("an unreadable list is one failure, not an exception",
          isinstance(out, list) and len(out) == 1 and "bad json" in out[0], True)

    print("[uninstall removes the OK-WW overlay file, and nothing else in OK-WW]")
    # gamesim U9 reported that no code removes ok_tasks/ark_overrides.py (its install cycle
    # deleted the file itself). It is removed: legacy-items.json lists it as a `file` item with
    # action `takeover`, and legacy.remove() deletes every remove/takeover item. Pinned here with
    # the real list, the real remove() and the real _delete_path.
    from pathlib import PureWindowsPath
    from ark_relay.features import okww_overlay
    OKWW_ROOT = PureWindowsPath(r"D:\ark\okww")     # the machine's OK-WW folder (legacy-items.json)
    want = PureWindowsPath(*okww_overlay._WORKING, okww_overlay.TASKS_DIR, okww_overlay.FILE_NAME)
    # handover\ next to legacy.py when packaged
    with mock.patch.object(legacy, "ITEMS", RELAY / "handover" / "legacy-items.json"):
        real_items = legacy.items()
        ours = [it for it in real_items if it.get("kind") == "file"
                and PureWindowsPath(it["path"]).name == okww_overlay.FILE_NAME]
        check("legacy-items.json lists the overlay file once, as removed at uninstall",
              [(it["action"] in ("remove", "takeover"), PureWindowsPath(it["path"]) == OKWW_ROOT / want) for it in ours],
              [(True, True)])
        asked = []
        legacy_with(legacy.items, lambda p: asked.append(PureWindowsPath(str(p))) or [], lambda *cmd: 0)
    check("remove() with the real list deletes the overlay file", OKWW_ROOT / want in asked, True)
    check("and nothing else under OK-WW's folder",
          [str(p) for p in asked if str(p).lower().startswith(str(OKWW_ROOT).lower() + "\\")
           and not (p.match("*.py.bak-*") and p.parent.name == "task")], [str(OKWW_ROOT / want)])
    root = tmpdir() / "okww"
    dest = okww_overlay.target(root)
    dest.parent.mkdir(parents=True)
    dest.write_text("# ours\n", encoding="utf-8")
    theirs = dest.parent / "user_task.py"           # a task the owner put there himself
    theirs.write_text("# his\n", encoding="utf-8")
    upstream = root.joinpath(*okww_overlay._WORKING, "src", "task", "DailyTask.py")
    upstream.parent.mkdir(parents=True)
    upstream.write_text("# upstream\n", encoding="utf-8")
    local = {**ours[0], "path": str(root.joinpath(*PureWindowsPath(ours[0]["path"]).relative_to(OKWW_ROOT).parts))} \
        if ours else {}
    failed, _ = quiet(legacy._remove_one, local, None) if ours else ([], None)
    check("the real removal of that item: our file gone, his task and upstream's file kept",
          (failed, dest.exists(), theirs.exists(), upstream.exists()), ([], False, True, True))

    print("[the uninstaller: 「中继已经重新开起来，什么都没删」 only for exit 3]")
    iss = _iss()
    branches = re.split(r"\n    (?:else )?if Rc ", _iss_proc(iss, "CurUninstallStepChanged"))
    restarted = [b.split("\n", 1)[0] for b in branches if "中继已经重新开起来，什么都没删" in b]
    check("that message sits only in the Rc = 3 branch", restarted, ["= 3 then"])
    seven = next((b for b in branches if b.startswith("= 7 then")), "")
    check("exit 7 shows what is left (uninstall-left.txt) and does not abort",
          ("UninstallLeft()" in seven, "RaiseException" in seven), (True, False))
    check("the left list is read from the file switch.py writes",
          "uninstall-left.txt" in iss and switch.UNINSTALL_LEFT.name == "uninstall-left.txt"
          if hasattr(switch, "UNINSTALL_LEFT") else False, True)
    other = next((b for b in branches if b.startswith("<> 0 then")), "")
    check("any other code starts the relay again before aborting",
          0 <= other.find("RunSwitch('start')") < other.find("RaiseException"), True)


def _part_manifest_covers_tree():
    """Every relay .py is in manifest.json, every entry exists, and make-manifest.py picks up a new file."""
    import json
    import shutil
    sys.path.insert(0, str(RELAY))

    original = (RELAY / "manifest.json").read_bytes()
    man = json.loads(original.decode("utf-8"))
    listed = set(man["files"])

    print("[顶层每个 .py 都在清单里]")
    top = {p.name for p in RELAY.glob("*.py")} - {"make-manifest.py"}
    check("顶层 .py 全覆盖", sorted(top - listed), [])
    check("service.py 在", "service.py" in listed, True)
    check("boot_stages.py 在（就是它没进清单，服务起不来）", "boot_stages.py" in listed, True)

    print("\n[ark_relay 包里每个 .py 都在清单里]")
    pkg = {p.relative_to(RELAY).as_posix() for p in (RELAY / "ark_relay").rglob("*.py")}
    check("包内 .py 全覆盖", sorted(pkg - listed), [])

    print("\n[清单里的每个文件都真的存在——否则部署会推一个空气]")
    check("清单无幽灵条目",
          sorted(f for f in listed if f != "RELEASE-NOTES.md" and not (RELAY / f).exists()), [])

    print("\n[新放一个文件进去，重新生成的清单必须收它]")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "relay"
        shutil.copytree(RELAY, copy,
                        ignore=shutil.ignore_patterns("tests", "state", "__pycache__"))
        (copy / "zz_manifest_probe.py").write_text("# 临时探针，测完就删\n", encoding="utf-8")
        out = subprocess.run([sys.executable, "make-manifest.py"], cwd=copy,
                             capture_output=True, text=True)
        check("生成器跑得起来", out.returncode, 0)
        again = json.loads((copy / "manifest.json").read_text(encoding="utf-8"))
        check("新文件被收进清单", "zz_manifest_probe.py" in again["files"], True)
        check("副本里的清单和真清单文件集一致（除探针）",
              sorted(set(again["files"]) - {"zz_manifest_probe.py"}), sorted(listed))

    check("真树里没留下探针", (RELAY / "zz_manifest_probe.py").exists(), False)
    check("真清单测试前后逐字节不变", (RELAY / "manifest.json").read_bytes() == original, True)


def _part_selfupdate_pyc_locked():
    """A locked .pyc under __pycache__ must not abort a landed selfupdate in either
    in-place mode (skipping version/announcement) or packaged mode (dropping the new version)."""
    import hashlib
    import json
    import zipfile
    sys.path.insert(0, str(RELAY))
    import pkg_layout
    from ark_relay.features import selfupdate as su
    body = b"# new code v20261126000002\nX = 2\n"
    rel = "ark_relay/sample.py"
    ver = 20261126000002
    manifest = {
        "version": ver,
        "files": {rel: hashlib.sha1(body).hexdigest()},
        "sha256": {rel: hashlib.sha256(body).hexdigest()},
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(rel, body)
    on_cos = {su.COS_LATEST: json.dumps({"version": ver}).encode(), f"{ver}/{su.MANIFEST}": json.dumps(manifest).encode(),
              f"{ver}/{su.COS_BUNDLE}": buf.getvalue()}

    class _FakeCos:
        prefix = "relay"
        host = "cos.local"

        def authorization(self, _m, _k):
            return "auth"

    real_unlink = Path.unlink

    def unlink_locked(self, missing_ok=False):
        if self.name == "locked.cpython-314.pyc":
            raise PermissionError(32, "being used by another process")
        return real_unlink(self, missing_ok=missing_ok)

    with mock.patch.multiple(su, _cos=lambda: _FakeCos(), _cos_get=lambda _cos, key, timeout=20: on_cos.get(key)):
        print("[就地模式：某个 .pyc 被占用抛 PermissionError，不影响版本落盘、清失败记录与通知]")
        root = tmpdir()
        (root / "state").mkdir()
        (root / "ark_relay" / "__pycache__").mkdir(parents=True)
        (root / rel).write_bytes(b"# old\nX = 1\n")
        locked_pyc = root / "ark_relay" / "__pycache__" / "locked.cpython-314.pyc"
        other_pyc = root / "ark_relay" / "__pycache__" / "other.cpython-314.pyc"
        locked_pyc.write_bytes(b"pyc-locked")
        other_pyc.write_bytes(b"pyc-other")
        (root / "state" / "update-failed.json").write_text('{"reason": "old"}', encoding="utf-8")
        with mock.patch.object(Path, "unlink", unlink_locked):
            got = su.check(root)
        check("updated list returned", got, [rel])
        check("new file landed", (root / rel).read_bytes(), body)
        check("other .pyc still removed", other_pyc.exists(), False)
        check("locked .pyc skipped cleanly", locked_pyc.exists(), True)
        check("version recorded on disk", su._applied_version(root), ver)
        check("stale failure cleared", su.take_failure(root), None)
        ann = su.take_announcement(root) or {}
        check("announcement recorded", (ann.get("version"), ann.get("files")), (ver, [rel]))

        print("[打包模式：暂存目录清理 .pyc 遇 PermissionError，新版目录照常切入不被删]")
        app = tmpdir()
        data = tmpdir()
        (data / "state").mkdir()
        here = app / "versions" / "20261126000001"
        (here / "ark_relay").mkdir(parents=True)
        (here / rel).write_bytes(b"# old\nX = 1\n")
        (app / "current.txt").write_text("20261126000001\n", encoding="utf-8")
        real_write_staged = su._write_staged

        def write_and_plant_pyc(st_root, *args, **kwargs):
            res = real_write_staged(st_root, *args, **kwargs)
            cache = st_root / "ark_relay" / "__pycache__"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "locked.cpython-314.pyc").write_bytes(b"pyc")
            return res

        with mock.patch.dict(os.environ, {"ARK_HOME": str(data)}):
            pkg_layout.link_state(here, pkg_layout.state_dir(data))
            pkg_layout.record_running_version(here)
            with mock.patch.object(su, "_write_staged", write_and_plant_pyc), mock.patch.object(Path, "unlink", unlink_locked):
                changed = pkg_layout.update(here, su.check)
        check("packaged update returned changed", changed, [rel])
        check("current.txt switched to new version", (app / "current.txt").read_text(encoding="utf-8").strip(), str(ver))
        check("new version folder kept on disk", (app / "versions" / str(ver) / rel).read_bytes(), body)


def _part_wave2_pkg_return_codes():
    """wave2 P0-9..P0-13 / P1-18 / P2-10 (12-05): every packaging step says when it failed.

    switch.py stop/start/resume/uninstall and the switch back on; the installer's stop
    before it copies; legacy.py's task query and exit code; the watchdog's session query,
    its alarm retries and its own errors; build.py's download; launch.py's version folder;
    pkg_deploy.py's two hashes and its ways back; the two CI smokes' fixtures and clean-up."""
    import hashlib
    import json
    import types
    sys.path.insert(0, str(ROOT / "packaging"))
    import legacy
    import switch

    print("[switch.stop(): each part tried, any failure is non-zero]")
    for wd, helper, relay, want in ((0, 0, 0, 0), (1, 0, 0, 1), (0, 1, 0, 1), (0, 0, 5, 5), (1, 0, 5, 5)):
        calls = []
        with mock.patch.multiple(switch, stop_watchdog=lambda wd=wd: calls.append("watchdog") or wd,
                                 end_relaunch_helpers=lambda helper=helper: calls.append("helper") or helper,
                                 run=lambda *cmd, relay=relay: calls.append("relay") or relay):
            rc, _ = _quiet(switch.stop)
        check(f"watchdog {wd} helper {helper} relay {relay}: exit {want}, all three tried",
              (rc, calls), (want, ["watchdog", "helper", "relay"]))

    print("[switch.start(): the task run's failure counts too]")
    for label, run_rc in (("watchdog up, schtasks /run exit 1: exit 1", 1), ("both: exit 0", 0)):
        with mock.patch.multiple(switch, start_watchdog=lambda: 0, run=lambda *cmd, rc=run_rc: rc):
            check(label, _quiet(switch.start)[0], run_rc)

    print("[switch.resume(): current.txt not put back still starts, and says so]")
    app = tmpdir() / "ArkRelay"
    (app / "versions" / "1310").mkdir(parents=True)
    (app / "versions" / "1310" / "app_main.py").write_text("", encoding="ascii")
    (app / "versions" / "1300").mkdir()                  # not complete
    (app / "current.txt").write_text("1310\n", encoding="ascii")
    started = []
    with mock.patch.multiple(switch, APP=app, start=lambda: started.append(1) or 0):
        rc, _ = _quiet(switch.resume, "1300")
    check("previous folder incomplete: started anyway, exit 1", (started, rc), ([1], 1))

    print("[switch._switch_on_new(): a failed step is a failed switch back on]")
    with mock.patch.multiple(switch, run=lambda *cmd: 1 if "/enable" in cmd else 0, start_watchdog=lambda: 0):
        rc, out = _quiet(switch._switch_on_new)
    check("task enable fails: exit 1, named", (rc, any("logon task enable" in x for x in out)), (1, True))

    print("[switch.uninstall(): the relay not stopped = nothing removed, exit 4]")
    steps = []
    with mock.patch.multiple(switch, stop=lambda: steps.append("stop") or 1,
                             _handover_rollback=lambda: steps.append("rollback") or 0,
                             UNINSTALL_LEFT=tmpdir() / "uninstall-left.txt"):
        rc, _ = _quiet(switch.uninstall)
    check("exit 4, AUTO-MAS not touched, nothing removed", (rc, steps), (switch.UNINSTALL_NOT_STOPPED, ["stop"]))
    code = _iss().split("[Code]", 1)[1]
    unins = _iss_proc(code, "CurUninstallStepChanged")
    check("the uninstaller's catch-all branch (Rc <> 0) starts the relay again and stops before deleting",
          "else if Rc <> 0 then" in unins and "RunSwitch('start')" in unins and "RaiseException(" in unins, True)

    print("[switch.uninstall(): a task folder that stays is listed (exit 7), not silently fine]")
    td = tmpdir()
    with mock.patch.multiple(switch, APP=td / "ArkRelay", stop=lambda: 0, _handover_rollback=lambda: 0,
                             run=lambda *cmd: 0, delete_task_folder=lambda: False, _mark_watchdog_stopped=lambda on: 0,
                             UNINSTALL_LEFT=td / "uninstall-left.txt"), \
            mock.patch.object(legacy, "remove", lambda: []):
        rc, _ = _quiet(switch.uninstall)
    left = (td / "uninstall-left.txt").read_text(encoding="utf-8") if (td / "uninstall-left.txt").exists() else ""
    check("exit 7, the folder named in uninstall-left.txt", (rc, "task folder: not done" in left),
          (switch.UNINSTALL_PARTIAL, True))

    print("[switch.stop_watchdog(): an unreadable state is not 'stopped'; not installed is]")

    class PyErr(Exception):
        def __init__(self, winerror):
            super().__init__(winerror)
            self.winerror = winerror

    def stop_wd(err):
        def query(name):
            raise PyErr(err)
        fakes = {"pywintypes": types.SimpleNamespace(error=PyErr),
                 "win32service": types.SimpleNamespace(SERVICE_STOPPED=1, SERVICE_RUNNING=4),
                 "win32serviceutil": types.SimpleNamespace(QueryServiceStatus=query)}
        with mock.patch.dict(sys.modules, fakes), \
                mock.patch.multiple(switch, run=lambda *c: 0, _mark_watchdog_stopped=lambda on: 0):
            return _quiet(switch.stop_watchdog)[0]

    check("not installed (1060): 0", stop_wd(1060), 0)
    check("access denied (5): 1", stop_wd(5), 1)

    print("[installer: PrepareToInstall refuses to copy over a relay that did not stop]")
    prep = _iss_proc(code, "PrepareToInstall")
    check("Exec's own result checked", "if not Exec(" in prep and "stop'," in prep, True)
    check("a non-zero stop code checked and turned into Result (Setup ends, nothing copied)",
          "else if Code <> 0 then" in prep and prep.count("Result := '") >= 2, True)

    print("[legacy.py: a task query that fails is a failure, the CLI exit says so]")
    with mock.patch.multiple(legacy, items=lambda: [{"kind": "task", "name": "ark-old", "action": "remove"}],
                             _task_names=mock.Mock(side_effect=RuntimeError("schtasks /query exit 1")),
                             TAKEOVER_RECORD=tmpdir() / "takeover.json"):
        failed, _ = _quiet(legacy.remove)
    check("remove() lists it", any("schtasks /query exit 1" in x for x in failed), True)
    with mock.patch.object(legacy.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"")):
        check("_task_names(): non-zero exit raises, not []", "exit 1" in _raised(legacy._task_names, exc=RuntimeError), True)
    with mock.patch.object(legacy.subprocess, "run", side_effect=subprocess.TimeoutExpired(["schtasks"], 30)):
        check("_task_names(): a time-out raises, not []", "did not run" in _raised(legacy._task_names, exc=RuntimeError), True)
    lsrc = (ROOT / "packaging" / "legacy.py").read_text(encoding="utf-8")
    check("CLI: exit 1 when anything was not removed", "raise SystemExit(1 if remove() else 0)" in lsrc, True)

    print("[watchdog: session unknown, alarm retries, its own errors, log rotation]")
    td = tmpdir()

    class WinErr(Exception):
        pass

    fakes = {
        "pywintypes": types.SimpleNamespace(error=WinErr),
        "servicemanager": types.SimpleNamespace(LogMsg=lambda *a: None, EVENTLOG_INFORMATION_TYPE=4,
                                                PYS_SERVICE_STARTED=1),
        "win32api": types.SimpleNamespace(GetSystemMetrics=lambda i: 0, CloseHandle=lambda h: None),
        "win32event": types.SimpleNamespace(CreateEvent=lambda *a: None, SetEvent=lambda e: None,
                                            WaitForSingleObject=lambda *a: 0, WAIT_TIMEOUT=258),
        "win32service": types.SimpleNamespace(SERVICE_ACCEPT_PRESHUTDOWN=0x100, SERVICE_CONTROL_PRESHUTDOWN=0xF,
                                              SERVICE_STOP_PENDING=3, SERVICE_AUTO_START=2),
        "win32serviceutil": types.SimpleNamespace(ServiceFramework=object),
        "win32ts": types.SimpleNamespace(WTSGetActiveConsoleSessionId=lambda: 1, WTS_CURRENT_SERVER_HANDLE=0,
                                         WTSUserName=5, WTSQuerySessionInformation=None),
    }
    with mock.patch.dict(sys.modules, fakes), mock.patch.dict(os.environ, {"ARK_HOME": str(td)}):
        W = _load("ark_watchdog_wave2", ROOT / "packaging" / "watchdog" / "ark_watchdog.py")
        W.win32ts.WTSQuerySessionInformation = mock.Mock(side_effect=WinErr("RPC server unavailable"))
        check("session query error: None (unknown), not False", W.someone_logged_on(), None)
        pushes, starts = [], []
        W.push = lambda text: pushes.append(text) or False
        W.main_running = lambda: False
        W.start_main = lambda: starts.append(1) or False
        W.someone_logged_on = lambda: None
        W._test_no_logon = lambda: False
        w = W.Watch()
        for t in range(0, W.NOBODY_LIMIT_S + 120, W.CHECK_S):
            w.tick(float(t), wall=1_000_000.0 + t)
        check("unknown session: no 「没人登录」 push, the relay still started",
              (any("没人登录" in p for p in pushes), bool(starts)), (False, True))

        def ticks(n, t):
            for _ in range(n):
                w.tick(t, wall=1_000_000.0 + t)
                t += W.CHECK_S
            return t

        pushes.clear()
        w = W.Watch()
        t = ticks(60, 0.0)                                   # 30 minutes of looks, nothing gets through
        downs = [p for p in pushes if "中继停了" in p]
        check("「中继停了」 never delivered: still tried after PUSH_TRIES (backing off), never marked done",
              (len(downs) > W.PUSH_TRIES, len(downs) < 30, w.alerted), (True, True, False))
        W.push = lambda text: pushes.append(text) or True
        ticks(int(W.PUSH_BACKOFF_MAX_S / W.CHECK_S) + 1, t)
        check("... and delivered once the bot takes it", w.alerted, True)

        pushes.clear()
        w = W.Watch()
        for k in range(W.TICK_ERROR_LIMIT):
            try:
                raise ValueError(f"boom {k}")
            except ValueError as exc:
                w.tick_failed(float(k), exc)
        log_text = W.LOG.read_text(encoding="utf-8")
        check("each failed look logs its traceback", ("Traceback" in log_text, "boom 2" in log_text), (True, True))
        check(f"{W.TICK_ERROR_LIMIT} in a row: one 「看门服务没能正常检查」 push",
              [p.split("\n")[0] for p in pushes], ["🔌 看门服务没能正常检查"])
        w.tick_ok()
        check("a normal look ends the run", (w.tick_errors, w.broken_alerted), (0, False))

        W.LOG.write_text("x" * W.LOG_MAX_BYTES, encoding="utf-8")
        W._log("after the limit")
        check("watchdog.log past LOG_MAX_BYTES moved to .1, the new line in a fresh file",
              (W.LOG.with_name(W.LOG.name + ".1").stat().st_size >= W.LOG_MAX_BYTES,
               W.LOG.read_text(encoding="utf-8").count("\n")), (True, 1))

    print("[build.py: the embeddable zip is checked against python.org's SHA-256]")
    build = _load("build_wave2", ROOT / "packaging" / "build.py")
    cache = tmpdir() / "cache"
    cache.mkdir()
    zip_name = Path(build.EMBED_URL).name
    good = b"good zip"
    timeouts = []

    def urlopen(url, timeout=None):
        timeouts.append(timeout)
        return contextlib.nullcontext(io.BytesIO(good))

    with mock.patch.object(build, "EMBED_SHA256", hashlib.sha256(good).hexdigest()), \
            mock.patch.object(build.urllib.request, "urlopen", urlopen):
        (cache / zip_name).write_bytes(b"half a zi")
        got, _ = _quiet(build.fetch_embed, cache)
        check("a cached zip that does not match: moved aside, fetched again, with a time-out",
              (got.read_bytes(), (cache / (zip_name + ".bad")).exists(), timeouts),
              (good, True, [build.DOWNLOAD_TIMEOUT_S]))
        _quiet(build.fetch_embed, cache)
        check("a matching cache is used as it is", len(timeouts), 1)
    (cache / zip_name).unlink()
    with mock.patch.object(build, "EMBED_SHA256", "0" * 64), mock.patch.object(build.urllib.request, "urlopen", urlopen):
        raised = _raised(_quiet, build.fetch_embed, cache, exc=SystemExit)
    check("a download that does not match: stops the build, leaves neither zip nor .tmp",
          (bool(raised), (cache / zip_name).exists(), (cache / (zip_name + ".tmp")).exists()), (True, False, False))
    check("EMBED_SHA256 is python.org's for 3.14.8 (api/v2 release_file, 12-05)",
          build.EMBED_SHA256, "a93abe456ab01bd96d7a085b3cdb6566b3063f4241360d114142fbdb07f0a310")

    print("[launch.py: a start never runs another version folder than current.txt names]")
    launch = _load("launch_wave2", ROOT / "packaging" / "launch.py")
    app = tmpdir()
    for name in ("100", "200"):
        (app / "versions" / name).mkdir(parents=True)
        (app / "versions" / name / "app_main.py").write_text("", encoding="ascii")
    launch.APP = app
    (app / "current.txt").write_text("100\n", encoding="ascii")
    check("current.txt good: its folder", launch._code_folder(start=True).name, "100")
    for label, text in (("names a folder that is not complete", "300"), ("empty", "")):
        (app / "current.txt").write_text(text + "\n", encoding="ascii")
        raised = _raised(lambda: launch._code_folder(start=True), exc=launch.CodeFolderError)
        check(f"start, current.txt {label}: CodeFolderError, not the newest folder", bool(raised) and "不自己换" in raised, True)
    (app / "current.txt").unlink()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        got = launch._code_folder(start=False)
    check("stop / rollback with current.txt missing: the newest complete folder, said on stderr",
          (got.name, "current.txt" in err.getvalue()), ("200", True))

    print("[pkg_deploy.py: both hashes, and ways back that say when they fail]")
    pd = _load("pkg_deploy_wave2", ROOT / "scripts" / "windows" / "pkg_deploy.py")
    app = tmpdir()
    inc = app / "versions" / pd.INCOMING
    inc.mkdir(parents=True)
    body = b"print('x')\n"
    (inc / "a.py").write_bytes(body)
    manifest = {"version": 7, "files": {"a.py": hashlib.sha1(body).hexdigest()}, "sha256": {"a.py": "0" * 64}}
    (inc / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    rc, out = _quiet(pd.commit, app)
    check("sha1 right, sha256 wrong: MISMATCH, nothing committed",
          (rc, any(x.startswith("MISMATCH") and "sha256" in x for x in out), inc.exists()), (1, True, True))
    manifest["sha256"] = {}
    (inc / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    rc, out = _quiet(pd.commit, app)
    check("no sha256 for a file: MISMATCH", (rc, any("no sha256" in x for x in out)), (1, True))

    print("[pkg_deploy.commit: evicts stale .incoming sys.modules after os.replace]")
    td = tmpdir()
    app = td / "ArkRelay"
    data = td / "data"
    data.mkdir()
    (app / "versions" / "20261205000000").mkdir(parents=True)
    (app / "current.txt").write_text("20261205000000\n", encoding="ascii")
    inc = app / "versions" / pd.INCOMING
    (inc / "ark_relay" / "features").mkdir(parents=True)
    # Simulate a pkg_layout that imports ark_relay.features while still inside .incoming
    stub_files = {
        "pkg_layout.py": (
            "from pathlib import Path\n"
            "import ark_relay.features\n"
            "def current(app): return (app / 'current.txt').read_text(encoding='ascii').strip()\n"
            "def state_dir(d): return d / 'state'\n"
            "def link_state(code, st): (code / 'state').mkdir(exist_ok=True)\n"
            "def _pin(code, v): pass\n"
            "def _set_current(app, name): (app / 'current.txt').write_text(name + '\\n', encoding='ascii')\n"
            "def _prune(app, keep): pass\n"
        ),
        "ark_relay/__init__.py": "",
        "ark_relay/features/__init__.py": "",
        "ark_relay/features/selfupdate.py": (
            "def _remember_version(code, ver):\n"
            "    (code / 'remembered.txt').write_text(f'{ver}|{__file__}', encoding='utf-8')\n"
        ),
    }
    raws = {rel: text.encode("utf-8") for rel, text in stub_files.items()}
    for rel, raw in raws.items():
        (inc / rel).write_bytes(raw)
    (inc / "manifest.json").write_text(json.dumps({
        "version": 20261206010000, "files": {rel: hashlib.sha1(raw).hexdigest() for rel, raw in raws.items()},
        "sha256": {rel: hashlib.sha256(raw).hexdigest() for rel, raw in raws.items()}}), encoding="utf-8")
    run_code = (
        "import importlib.util, pathlib, sys\n"
        f"spec = importlib.util.spec_from_file_location('pd', {str(ROOT / 'scripts/windows/pkg_deploy.py')!r})\n"
        "pd = importlib.util.module_from_spec(spec); spec.loader.exec_module(pd)\n"
        f"pd.DATA = pathlib.Path({str(data)!r})\n"
        f"sys.exit(pd.commit(pathlib.Path({str(app)!r})))\n"
    )
    r = subprocess.run([sys.executable, "-c", run_code], capture_output=True, text=True)
    rem = (app / "versions" / "20261206010000" / "remembered.txt")
    check("commit succeeds after .incoming pre-imported ark_relay.features and loads selfupdate from new dir",
          (r.returncode, (app / "current.txt").read_text(encoding="ascii").strip(),
           rem.is_file() and "20261206010000" in rem.read_text(encoding="utf-8")
           and ".incoming" not in rem.read_text(encoding="utf-8")),
          (0, "20261206010000", True))

    app = tmpdir()
    (app / "runtime").mkdir()
    ops = types.SimpleNamespace(start_type=lambda: "AUTO", start_watchdog=lambda: "not running 60 s after the start")
    rc, out = _quiet(pd.runtime_back, app, ops)
    check("runtime-back, nothing to put back but the watchdog does not start: exit 1",
          (rc, out[-1].startswith("RUNTIME_BACK_FAIL")), (1, True))
    ops.start_watchdog = lambda: ""
    rc, out = _quiet(pd.runtime_back, app, ops)
    check("... and with it running: exit 0", (rc, out[-1]), (0, "RUNTIME_BACK nothing"))

    app = tmpdir()
    prev = app / pd.APPFILES_PREV
    prev.mkdir()
    (prev / "launch.py").write_text("old", encoding="utf-8")
    (app / "launch.py").mkdir()                          # a directory there: the rename back fails
    rc, out = _quiet(pd.appfiles_back, app)
    check("appfiles-back that cannot put a file back: exit 1, APPFILES_PREV kept for a hand fix",
          (rc, out[-1].startswith("APPFILES_BACK_FAIL"), (prev / "launch.py").exists()), (1, True, True))

    d = tmpdir() / "x"
    d.mkdir()
    with mock.patch.object(pd.shutil, "rmtree", side_effect=PermissionError(5, "Access is denied")):
        why = pd._rmtree(d)
    check("_rmtree: a folder that will not go is said, not ignored", "not removed" in why, True)
    check("_rmtree: gone already is fine", pd._rmtree(d.parent / "never"), "")
    import ast
    src = (ROOT / "scripts" / "windows" / "pkg_deploy.py").read_text(encoding="utf-8")
    check("pkg_deploy.py: no rmtree(..., ignore_errors=True) call left",
          [n.lineno for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)
           and getattr(n.func, "attr", getattr(n.func, "id", "")) == "rmtree"
           and any(k.arg == "ignore_errors" for k in n.keywords)], [])

    print("[CI smokes: state.db fixtures, scripts.yaml, every process and file closed]")
    sw = (ROOT / "scripts" / "ci" / "package_switch_smoke.py").read_text(encoding="utf-8")
    sm = (ROOT / "scripts" / "ci" / "package_smoke.py").read_text(encoding="utf-8")
    check("both release what they started on every way out (__main__ finally)",
          ("release_owned()" in sw.split('if __name__ == "__main__":', 1)[1],
           "_release()" in sm.split('if __name__ == "__main__":', 1)[1]), (True, True))
    check("package_smoke checks switch.py stop's exit", "3b stopped before the task's start" in sm, True)

    sys.path.insert(0, str(ROOT / "scripts" / "ci"))
    smoke = _load("package_switch_smoke_wave2", ROOT / "scripts" / "ci" / "package_switch_smoke.py")
    td = tmpdir()
    sd = td / "state"
    smoke.seed_state(sd, {"done_week": "2026-W49", "restore_to": "Chernobog"})
    import sqlite3 as _sq
    with contextlib.closing(_sq.connect(sd / "state.db")) as con:
        row = con.execute("SELECT value FROM kv WHERE section='weekly' AND key='annihilation'").fetchone()
    check("seed_state: weekly.annihilation in state.db as the relay keeps it",
          json.loads(row[0]), {"done_week": "2026-W49", "restore_to": "Chernobog"})
    sys.path.insert(0, str(RELAY))
    from ark_relay.core import statestore as _ss
    check("... and the relay's own StateStore reads it", _ss.StateStore(sd, read_only=True).get("weekly", "annihilation"),
          {"done_week": "2026-W49", "restore_to": "Chernobog"})
    mas = td / "mas"
    (mas / "config").mkdir(parents=True)
    import fake_automas as F
    (mas / "config" / "scripts.yaml").write_text(json.dumps({
        "order": [{"uid": F.MAA, "type": "MaaConfig"}],
        "data": {F.MAA: {"Info": {"Name": "MAA"}, "Run": {"IfCheckGameUpdate": True, "IfAutoInstallGameApk": False},
                         "users": {"order": [{"uid": F.UID, "type": "MaaUserConfig"}],
                                   "data": {F.UID: {"Info": {"Name": "u"}, "Task": {"Annihilation": "Close"},
                                                    "Data": {"AnnihilationCompletedWeek": "2026-W40"}}}}}}}),
        encoding="utf-8")
    (mas / "config" / "Config.json").write_text(json.dumps({"Start": {"IfSelfStart": False}}), encoding="utf-8")
    check("fake_values reads the v5.10 layout (Annihilation in Task)", smoke.fake_values(mas),
          {"Annihilation": "Close", "AnnihilationCompletedWeek": "2026-W40", "IfCheckGameUpdate": True,
           "IfAutoInstallGameApk": False, "IfSelfStart": False})


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_pkg_appfiles_update,
        _part_pkg_install_messages,
        _part_pkg_layout_names,
        _part_pkg_pin_whole_write,
        _part_pkg_runtime_update,
        _part_pkg_stale_package_dirs,
        _part_pkg_state_dir,
        _part_pkg_switch_failed_announce,
        _part_pkg_switch_flushed,
        _part_pkg_watchdog_update,
        _part_stop_denied,
        _part_stop_push_errwatch_budget,
        _part_switch,
        _part_manifest_covers_tree,
        _part_selfupdate_pyc_locked,
        _part_wave2_pkg_return_codes,
    ]))
