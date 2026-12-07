"""Mac operational tools: order inbox CLI, deploy smoke gates, and wingui guards."""
from __future__ import annotations

# ruff: noqa: PLC0415
import sys
from pathlib import Path

from _parts import check, run_parts, run_pooled, stage_mac_script, tmpdir


def _part_order_now_confirmed():
    """scripts/mac/order-now.sh refuses a changing order without "confirmed": true."""
    import json
    import os
    import subprocess

    ROOT = Path(__file__).resolve().parents[2]
    SCRIPT = stage_mac_script(ROOT, "order-now.sh")
    sys.path.insert(0, str(ROOT / "relay"))
    from ark_relay.features.commands import MUTATING


    # A home with the push config and a curl that only notes it was called.
    home = tmpdir()
    (home / ".config" / "ark").mkdir(parents=True)
    (home / ".config" / "ark" / "push.env").write_text("ARK_PHONE_TOPIC=test-topic-not-real\nARK_PHONE_PIN=0000\n",
                                                      encoding="utf-8")
    curl = home / "bin" / "curl"
    curl.parent.mkdir()
    curl.write_text(f"#!/bin/sh\ntouch '{home}/curl-called'\nprintf 200\n", encoding="utf-8")
    curl.chmod(0o755)
    env = {**os.environ, "HOME": str(home), "PATH": f"{home}/bin:{Path(sys.executable).parent}:{os.environ['PATH']}"}

    def run(body: dict) -> tuple[int, str, bool]:
        """(exit code, output, whether the fake curl was called)."""
        sent = home / "curl-called"
        sent.unlink(missing_ok=True)
        r = subprocess.run(["bash", str(SCRIPT), json.dumps(body, ensure_ascii=False)],
                           capture_output=True, env=env, timeout=30)
        return r.returncode, (r.stderr + r.stdout).decode("utf-8", "replace"), sent.exists()


    print("[a changing order without confirmed: stopped here, not sent]")
    code, out, sent = run({"action": "set_master", "game": "鸣潮", "path": "x", "value": 2})
    check("exit code non-zero", code != 0, True)
    check("says confirmed is needed", '"confirmed": true' in out, True)
    check("not sent", sent, False)

    code, out, sent = run({"action": "set_stage", "value": "1-7", "confirmed": False})
    check("confirmed false is stopped too", (code != 0, sent), (True, False))

    print("\n[confirmed, or not a changing order: sent as before]")
    code, out, sent = run({"action": "set_master", "confirmed": True, "game": "鸣潮", "path": "x", "value": 2})
    check("confirmed set_master is sent", (code, sent), (0, True))
    code, out, sent = run({"action": "tacet_shots", "on": False})
    check("a non-changing order needs no confirmed", (code, sent), (0, True))

    print("\n[the list is the relay's own]")
    check("set_master, set_config and run_now are changing orders", {"set_master", "set_config", "run_now"} <= MUTATING, True)


def _part_order_push_main():
    """scripts/mac/order.sh writes the inbox to main only."""
    import json
    import os
    import shutil
    import subprocess

    SCRIPT = stage_mac_script(Path(__file__).resolve().parents[2], "order.sh")


    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


    def setup(tmp):
        origin, work = tmp / "origin.git", tmp / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
        git(work, "config", "user.email", "t@example.com")
        git(work, "config", "user.name", "t")
        (work / "scripts" / "mac").mkdir(parents=True)
        shutil.copy(SCRIPT, work / "scripts" / "mac" / "order.sh")
        # scripts/mac/order.sh imports ark_relay.features.phone.commands
        features = work / "relay" / "ark_relay" / "features"
        features.mkdir(parents=True)
        for pkg in (features.parent, features):
            (pkg / "__init__.py").write_text("")
        (features / "commands.py").write_text("ALLOWED = {'skip_shutdown': None}\n")
        (work / "queue").mkdir()
        (work / "queue" / "config.json").write_text(json.dumps(
            {"version": 1, "name": "空（安全状态）", "note": "", "commands": []}, ensure_ascii=False) + "\n")
        git(work, "symbolic-ref", "HEAD", "refs/heads/main")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "init")
        git(work, "push", "-q", "origin", "main")


    TEMPLATE = tmpdir()
    setup(TEMPLATE)

    def fresh():
        """A copy of the set-up origin and clone, the clone's origin pointed at the copy: each case gets
        the same pair setup() makes, without running its git commands again."""
        tmp = tmpdir()
        for name in ("origin.git", "work"):
            shutil.copytree(TEMPLATE / name, tmp / name, symlinks=True)
        git(tmp / "work", "remote", "set-url", "origin", str(tmp / "origin.git"))
        return tmp, tmp / "origin.git", tmp / "work"


    py_dir = str(Path(sys.executable).parent)

    def run(work, tmp, *args):
        env = dict(os.environ, HOME=str(tmp / "home"), PATH=f"{py_dir}:{os.environ['PATH']}")
        (tmp / "home").mkdir(exist_ok=True)
        return subprocess.run(["bash", str(work / "scripts" / "mac" / "order.sh"), *args],
                              capture_output=True, text=True, env=env, timeout=60)


    def origin_branches(origin):
        return sorted(git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


    print("[a branch with commits of its own: the 10-10 03:0x case]")
    tmp, origin, work = fresh()
    main_before = git(origin, "rev-parse", "main")
    git(work, "checkout", "-q", "-b", "acc-yw-manual-1009")
    (work / "notes.txt").write_text("side work\n")
    git(work, "add", "notes.txt")
    git(work, "commit", "-q", "-m", "side work")
    box_before = (work / "queue" / "config.json").read_text()
    r = run(work, tmp, "--clear")
    check("exits non-zero", r.returncode != 0, True)
    check("says why", "not at origin/main" in r.stderr, True)
    check("inbox file untouched", (work / "queue" / "config.json").read_text() == box_before, True)
    check("origin main unchanged", git(origin, "rev-parse", "main"), main_before)
    check("no branch pushed to origin", origin_branches(origin), ["main"])

    print("[a branch sitting on origin/main, with another file staged]")
    tmp, origin, work = fresh()
    git(work, "checkout", "-q", "-b", "acc-other")
    (work / "staged-by-someone.txt").write_text("not mine\n")
    git(work, "add", "staged-by-someone.txt")
    r = run(work, tmp, "--clear")
    check("got past the guard", "not at origin/main" in r.stderr, False)
    check("pushed", "已推上 GitHub" in r.stdout, True)
    check("only main on origin", origin_branches(origin), ["main"])
    files = git(origin, "show", "--name-only", "--format=", "main").split()
    check("the commit holds the inbox only", files, ["queue/config.json"])
    check("origin main has the new version", json.loads(git(origin, "show", "main:queue/config.json"))["version"] > 1, True)
    check("the staged file stays staged, not committed", git(work, "diff", "--cached", "--name-only"), "staged-by-someone.txt")

    print("[--show reads without a fetch or a check]")
    tmp, origin, work = fresh()
    git(work, "checkout", "-q", "-b", "elsewhere")
    (work / "x.txt").write_text("x\n")
    git(work, "add", "x.txt")
    git(work, "commit", "-q", "-m", "x")
    r = run(work, tmp, "--show")
    check("--show still works off main", r.returncode, 0)


def _part_deploy_pkg_bash32():
    """deploy-pkg.sh under macOS /bin/bash 3.2, a UTF-8 locale and set -u."""
    import os
    import re
    import subprocess

    ROOT = Path(__file__).resolve().parents[2]
    SH = (ROOT / "scripts" / "mac" / "lib" / "deploy-pkg.sh").read_text(encoding="utf-8")
    BASH = "/bin/bash"
    ENV = {**os.environ, "LC_ALL": "en_US.UTF-8"}


    def bash(script: str):
        r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=ENV)
        return r.returncode, r.stdout + r.stderr


    if not Path(BASH).exists():
        print("  - no /bin/bash here, nothing to check")
        sys.exit(0)

    print("[no $NAME right before a non-ASCII character]")
    bare = [ln.strip() for ln in SH.splitlines() if re.search(r"\$[A-Za-z_][A-Za-z_0-9]*[^\x00-\x7F]", ln)]
    check("lines with a bare $NAME before a non-ASCII character", bare, [])

    STUBS = r"""
set -euo pipefail
SSH_OPTS=(-o ConnectTimeout=15); USER_AT=Administrator@host
APP_WIN='C:\Program Files\ArkRelay'; PKG_DEPLOY='C:\x\ark-pkg-deploy.py'; WATCH_PY='C:\x\w.py'
PREV=41; NEW=42; VER=20261013000000; T0='2026-10-13 11:00:00'; INC='C:\x\.incoming'
APPFILES_WHY=boom; RUNTIME_WHY=boom; MC_STATE='C:\Program Data\ark'; RUNTIME_PY_EXE='C:\x\python.exe'
FAILED_WHY="上线后没稳住：test"; RUNTIME_TOUCHED=0; APPFILES_SWAPPED=0; BACK45_BAD="back 命令失败；"; ROLLBACK_BAD=""
STATE=Stopped; CURRENT=42; WATCH_OUT=$(mktemp)
ssh() { :; }
scp() { :; }
pkg_py() { case "$*" in *" watch "*) echo "WATCH_OK" ;; *" back "*) echo "BACK to 41" ;; esac; }
pkg_py_at() { :; }
pkg_restart() { STATE=Running; CURRENT=$PREV; }
"""

    print("[the way back runs to its end]")
    start = SH.find("pkg_way_back() {")
    end = SH.find("  exit 13\nfi\n", start)
    check("way-back block found", start >= 0 and end > start, True)
    block = SH[start:end + len("  exit 13\nfi\n")]
    rc, out = bash(STUBS + block)
    check("way back exits 12 (previous version holds)", rc, 12)
    check("way back names the previous version", "自动退回上一版 41（" in out, True)
    check("way back reports it held", "已自动退回上一版 41，" in out, True)

    print("[every other echo naming a variable next to a non-ASCII character]")
    lines = [ln.strip() for ln in SH.splitlines()
             if ln.strip().startswith("echo ") and re.search(r"\$\{?[A-Za-z_][A-Za-z_0-9]*\}?[^\x00-\x7F]", ln)]
    check("found the echo lines", len(lines) >= 7, True)
    for ln in lines:
        rc, out = bash(STUBS + ln + "\n")
        check(f"exit 0: {ln[:60]}", rc, 0)


def _part_deploy_smoke_gate():
    """deploy-relay.sh: the smoke runs before COS, and a failed smoke takes the way back."""
    import os
    import subprocess

    ROOT = Path(__file__).resolve().parents[2]
    SH = (ROOT / "scripts" / "mac" / "deploy-relay.sh").read_text(encoding="utf-8")


    print("[where the smoke sits]")
    pos = {k: SH.find(k) for k in ("# <<< deploy steps 3-5.2", "# >>> smoke gate", "grep -q '^SMOKE_OK$'",
                                   "# <<< smoke gate", 'if [ -n "$PATCH_TROUBLE" ]; then',
                                   'printf \'%s\' "$NOTES_SHA" > "$NOTES_STAMP"',
                                   'publish-cos.py"', 'echo "✅ 部署完成')}
    check("every anchor is there", [k for k, v in pos.items() if v < 0], [])
    order = list(pos.values())
    check("watch, then the smoke, then the patch check (it rolls back, so before the notes stamp and COS), "
          "then the notes stamp, then COS, then 部署完成", order == sorted(order), True)
    check("the patch check exists once (moved, not copied)", SH.count('if [ -n "$PATCH_TROUBLE" ]; then'), 1)
    check("one smoke only", SH.count("ark-smoke.py $SMOKE_ARGS"), 1)

    start, end = SH.find("# >>> smoke gate"), SH.find("# <<< smoke gate")
    block = SH[start:end] if 0 <= start < end else "exit 99\n"
    # 冒烟失败走的是 deploy-pkg.sh 里唯一那份回退 pkg_way_back
    PKG = (ROOT / "scripts" / "mac" / "lib" / "deploy-pkg.sh").read_text(encoding="utf-8")
    wb0 = PKG.find("pkg_way_back() {")
    way_back = PKG[wb0:PKG.find("\n}\n", wb0) + 3] if wb0 >= 0 else "exit 98\n"


    def run(smoke_out: str, *, back_holds: bool = True, appfiles: int = 0, smoke_rc: int = 0, runtime: int = 0):
        """(exit code, stdout, calls) of the smoke gate block for one case."""
        calls = tmpdir() / "calls"
        script = f"""
set -euo pipefail
LOG={str(calls)!r}
HERE={str(ROOT / "relay")!r}
SSH_OPTS=(-o ConnectTimeout=15)
USER_AT=Administrator@host
CHANGED="ark_relay/core/texts.py"
SMOKE_PY='"C:\\py\\python.exe"'; SMOKE_ARGS="--pkg-version=42"
WATCH_PY='C:\\Users\\Administrator\\ark-deploy-watch.py'
PKG_DEPLOY='C:\\Users\\Administrator\\ark-pkg-deploy.py'
APP_WIN='C:\\Program Files\\ArkRelay'
PREV=41; PREV_VER=20261012000000; T0='2026-10-13 11:00:00'
APPFILES_SWAPPED={appfiles}; RUNTIME_TOUCHED={runtime}; RUNTIME_PY_EXE='C:\\x\\.incoming\\python.exe'
STATE=Running; CURRENT=42
WATCH_OUT=$(mktemp)
ssh() {{
  echo "ssh $*" >>"$LOG"
  case "$*" in
    *ark-smoke.py*) printf '%s\\n' "$SMOKE_OUT"; return "$FAKE_SMOKE_RC" ;;
  esac
}}
scp() {{ echo "scp $*" >>"$LOG"; }}
pkg_py() {{
  echo "pkg_py $*" >>"$LOG"
  case "$*" in *" watch "*) echo "WATCH_OK" ;; *" back "*) echo "BACK to 41" ;; esac
}}
pkg_py_at() {{ echo "pkg_py_at $2 $3" >>"$LOG"; }}
pkg_restart() {{ echo "pkg_restart" >>"$LOG"; STATE=$BACK_STATE; CURRENT=$PREV; }}
{way_back}
{block}
echo "GATE_PASSED"
"""
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env={**os.environ, "SMOKE_OUT": smoke_out, "FAKE_SMOKE_RC": str(smoke_rc), "LC_ALL": "en_US.UTF-8",
                                "BACK_STATE": "Running" if back_holds else "Stopped"})
        if r.stderr.strip():
            print("    bash stderr:", r.stderr.strip()[-300:])
        got = calls.read_text().splitlines() if calls.exists() else []
        return r.returncode, r.stdout, got


    def kinds(calls):
        out = []
        for c in calls:
            w = c.split()
            if w[0] in ("pkg_py", "pkg_py_at"):
                out.append(w[0] + " " + w[2] if len(w) > 2 else c)
            elif w[0] == "ssh":
                out.append("ssh " + next((k for k in ("ark-smoke.py", "del", "restore", "watch") if k in c), "?"))
            else:
                out.append(w[0])
        return out


    OK = "SMOKE 导入 3 个模块（共 90 个），失败 0 个\nSMOKE_OK"
    BAD = "SMOKE 导入 3 个模块（共 90 个），失败 1 个\nSMOKE_FAIL\n  import ark_relay.core.texts 失败：SyntaxError"

    print("\n[installed relay, smoke passes: on to COS, nothing put back]")
    rc, out, calls = run(OK)
    check("the block falls through", (rc, "GATE_PASSED" in out), (0, True))
    check("no way back", [k for k in kinds(calls) if k not in ("scp", "ssh ark-smoke.py", "ssh del")], [])

    print("\n[installed relay, smoke fails: the previous version back, restarted, watched]")
    rc, out, calls = run(BAD, appfiles=1)
    check("exit 7, never reaches COS", (rc, "GATE_PASSED" in out), (7, False))
    check("back to the previous folder, the swapped files back, restart, 60 s rollback watch",
          [k for k in kinds(calls) if k not in ("scp", "ssh ark-smoke.py", "ssh del")],
          ["pkg_py back", "pkg_py appfiles-back", "pkg_restart", "pkg_py watch"])
    check("back names the previous folder", any(c.endswith("back C:\\Program Files\\ArkRelay 41") for c in calls), True)
    check("the rollback watch expects the previous folder",
          any(" watch " in c and "60 rollback 41 --pkg" in c for c in calls), True)
    check("the reason and the way back are printed", ("SyntaxError" in out, "已自动退回上一版" in out), (True, True))

    print("\n[smoke fails on a deploy that swapped the runtime: the runtime goes back first]")
    rc, out, calls = run(BAD, runtime=1)
    check("exit 7, runtime-back on the new runtime's python before current.txt back",
          (rc, [k for k in kinds(calls) if k.startswith("pkg_py")][:2]), (7, ["pkg_py_at runtime-back", "pkg_py back"]))

    print("\n[installed relay, smoke fails and the previous version does not come back up]")
    rc, out, calls = run(BAD, back_holds=False)
    check("exit 13", (rc, "必须立刻有人处理" in out), (13, True))
    check("no appfiles-back when this deploy swapped none", "pkg_py appfiles-back" in kinds(calls), False)

    print("\n[the smoke gate has no old-service way back any more (ark-relay retired 10-11)]")
    rc, out, calls = run(BAD, back_holds=True)
    check("a failed smoke always takes the installed relay's way back", (rc, "pkg_py back" in kinds(calls)), (7, True))

    print("\n[the real smoke exits 1 on SMOKE_FAIL: under set -e that used to end the deploy before the way back]")
    rc, out, calls = run(BAD, smoke_rc=1, appfiles=1)
    check("exit 7 with the previous version back (not a bare abort with the broken one left live)",
          (rc, "pkg_py back" in kinds(calls), "pkg_restart" in kinds(calls), "退出码 1" in out), (7, True, True, True))
    rc, out, calls = run(OK, smoke_rc=1)
    check("SMOKE_OK but a non-zero exit is still a failure", (rc, "pkg_py back" in kinds(calls)), (7, True))

    print("\n[a smoke that answers nothing is a failure too]")
    rc, out, calls = run("")
    check("exit 7 and the way back ran", (rc, "pkg_py back" in kinds(calls)), (7, True))


def _part_wingui_guards():
    """scripts/mac/wingui.sh (2026-11-19): no input while the echo farm runs, a launch budget
    that covers the machine's own wait, ERR is a non-zero exit, every call logged."""
    import os
    import re
    import subprocess

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ark_relay.core import statestore

    ROOT = Path(__file__).resolve().parents[2]
    MAC = ROOT / "scripts" / "mac"
    WINGUI = stage_mac_script(ROOT, "wingui.sh")
    FAKE = tmpdir("wingui-")
    (FAKE / "bin").mkdir()
    (FAKE / "tmp").mkdir()
    # The machine's relay Python running what wingui.sh feeds it on stdin, for real: launch.py ->
    # current version (this checkout) -> busy, against a real state.db under FAKE_DIR/state.
    import shutil
    (FAKE / "app" / "versions").mkdir(parents=True); (FAKE / "app" / "current.txt").write_text("v1", encoding="ascii")
    shutil.copy(ROOT / "packaging" / "launch.py", FAKE / "app" / "launch.py"); (FAKE / "app" / "versions" / "v1").symlink_to(ROOT / "relay")
    (FAKE / "bin" / "remote_py.py").write_text(
        "import os, sys\n"
        "src = sys.stdin.read().replace(r'C:\\Program Files\\ArkRelay\\launch.py',"
        f" {str(FAKE / 'app' / 'launch.py')!r})\n"
        "os.environ['ARK_HOME'] = os.environ['FAKE_DIR']\n"
        "sys.argv = ['-']\n"
        "exec(compile(src, '<remote>', 'exec'), {'__name__': '__main__'})\n", encoding="utf-8")
    # ssh: the state read (the relay's Python on stdin) runs remote_py.py, the result read
    # from gui.txt (none = not written yet), anything else is the scheduled task.
    (FAKE / "bin" / "ssh").write_text(
        "#!/bin/sh\n"
        f"F=\"${{FAKE_CASE_DIR:-{FAKE}}}\"\n"
        'case "$*" in\n'
        '  *"type C:"*ark-gui.txt*) [ -f "$F/gui.txt" ] && cat "$F/gui.txt"; exit 0 ;;\n'
        '  *python.exe*) printf "%s\\n" "ssh STATE-READ $*" >>"$F/calls"; '
        f'FAKE_DIR="$F" "{sys.executable}" "{FAKE}/bin/remote_py.py" ;;\n'
        '  *) printf "%s\\n" "ssh $*" >>"$F/calls"; if [ -f "$F/start.txt" ]; then cat "$F/start.txt"; else echo STARTED; fi ;;\n'
        'esac\n', encoding="utf-8")
    # scp: an upload is kept as pushed-<name>, a download writes a stand-in picture.
    (FAKE / "bin" / "scp").write_text(
        "#!/bin/sh\n"
        f"F=\"${{FAKE_CASE_DIR:-{FAKE}}}\"\n"
        'printf "%s\\n" "scp $*" >>"$F/calls"\n'
        'src=""; dst=""; for a in "$@"; do src="$dst"; dst="$a"; done\n'
        'case "$dst" in *:*) cp "$src" "$F/pushed-${dst##*/}" ;; *) printf PNG >"$dst" ;; esac\n',
        encoding="utf-8")
    os.symlink("/usr/bin/true", FAKE / "bin" / "sleep")   # the wait loop, instantly
    for f in (FAKE / "bin" / "ssh", FAKE / "bin" / "scp"):
        f.chmod(0o755)
    LOG = FAKE / "actions.log"
    FARM = {"queues": {"echo_farm": {"boss": 2, "name": "千傀重楼", "weekly": True,
                                     "until": "2099-11-19 21:15", "started": "2099-11-19 16:13"}}}
    PY_DIR = str(Path(sys.executable).parent)

    def seed_db(state: "dict | bytes | None", target: Path = FAKE) -> None:
        """target/state/state.db holding `state` ({section: {key: value}}); bytes: exactly those bytes;
        None: no state.db at all."""
        target = target / "state"
        target.mkdir(exist_ok=True)
        for name in ("state.db", "state.db-wal", "state.db-shm"):
            (target / name).unlink(missing_ok=True)
        statestore._LAST_GOOD.pop(str(target / "state.db"), None)
        if isinstance(state, bytes):
            (target / "state.db").write_bytes(state)
        if not isinstance(state, dict):
            return
        statestore._open_conn(target / "state.db", init=True).close()
        store = statestore.StateStore(target)
        for sec, kv in state.items():
            for k, v in kv.items():
                store.set(sec, k, v)

    def env_for(log: str = os.devnull, case_dir: Path = FAKE, **extra: str) -> dict:
        """The fake machine first on PATH; an ARK_GUI_* switch from outside never leaks into a case."""
        env = {**os.environ, "PATH": f"{FAKE / 'bin'}:{PY_DIR}:{os.environ['PATH']}", "ARK_HOST": "test-host",
               "ARK_ACTION_LOG": log, "TMPDIR": str(case_dir / "tmp"), "FAKE_CASE_DIR": str(case_dir), **extra}
        for k in ("ARK_GUI_WAIT", "ARK_GUI_POLL", "ARK_GUI_WHILE_BUSY"):
            if k not in extra:
                env.pop(k, None)
        return env

    def run_iso(tag: str, *args: str, state: "dict | bytes | None", gui: "str | None",
                start_txt: "str | None" = None, **extra: str):
        cdir = FAKE / f"case-{tag}"
        (cdir / "tmp").mkdir(parents=True, exist_ok=True)
        seed_db(state, cdir)
        if gui is not None:
            (cdir / "gui.txt").write_text(gui, encoding="utf-8")
        if start_txt is not None:
            (cdir / "start.txt").write_text(start_txt, encoding="utf-8")
        env = env_for(str(LOG) if extra.pop("log", None) else os.devnull, case_dir=cdir, **extra)
        r = subprocess.run(["bash", str(WINGUI), *args], capture_output=True, env=env, timeout=60)
        calls = (cdir / "calls").read_text(encoding="utf-8") if (cdir / "calls").exists() else ""
        return r.returncode, (r.stderr + r.stdout).decode("utf-8", "replace"), calls, cdir

    def run(*args: str, state: "dict | bytes | None", gui: "str | None", **extra: str):
        for name in ("calls", "gui.txt"):
            (FAKE / name).unlink(missing_ok=True)
        for old in FAKE.glob("pushed-*"):
            old.unlink()
        for old in (FAKE / "tmp").glob("*"):
            old.unlink()
        seed_db(state)
        if gui is not None:
            (FAKE / "gui.txt").write_text(gui, encoding="utf-8")
        # The action log only where a check reads it (log=True): writing it starts python3 for the redaction, and
        # thirty-odd calls of that kept this file over the deploy's 10 s a file (2026-11-20).
        env = env_for(str(LOG) if extra.pop("log", None) else os.devnull, **extra)
        r = subprocess.run(["bash", str(WINGUI), *args], capture_output=True, env=env, timeout=60)
        calls = (FAKE / "calls").read_text(encoding="utf-8") if (FAKE / "calls").exists() else ""
        return r.returncode, (r.stderr + r.stdout).decode("utf-8", "replace"), calls

    def pushed_ps1() -> str:
        p = FAKE / "pushed-ark-gui.ps1"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    print("[echo farm running: the relay's busy check refuses input before anything reaches the machine]")
    code, out, calls = run("key", "esc", state=FARM, gui="cmd=esc\nsent esc")
    check("key refused, exit 7", code, 7)
    check("says how to stop first", "echo_farm_stop" in out, True)
    check("gives the resume order with its boss and end", '"boss": 2' in out and '"until": "21:15"' in out, True)
    check("nothing pushed, no task started", ("ark-gui.ps1" in calls, "schtasks" in calls), (False, False))
    read_line = next((ln for ln in calls.splitlines() if "STATE-READ" in ln), "")
    check("the state is read by the relay's own Python, the command line holding exactly 2 double quotes",
          (read_line.endswith('"C:\\Program Files\\ArkRelay\\runtime\\python\\python.exe" -X utf8 -'),
           read_line.count('"')), (True, 2))
    farm_actions = (("click", "960", "540"), ("launch",), ("focus",), ("scroll", "-3"), ("seq", "focus; wait 100"))
    farm_res = run_pooled(lambda idx_a: run_iso(f"farm{idx_a[0]}", *idx_a[1], state=FARM, gui="x")[0],
                          list(enumerate(farm_actions)), max_workers=5)
    for action, rc in zip(farm_actions, farm_res, strict=True):
        check(f"{action[0]} refused too", rc, 7)

    print("\n[shot is read-only: never stopped, never reads the state]")
    code, out, calls = run("shot", state=FARM, gui="cmd=shot\nshot 1920x1080 22:00:00")
    check("shot goes through", code, 0)
    check("shot does not read the relay state", "STATE-READ" in calls, False)

    print("\n[ARK_GUI_WHILE_BUSY=1 is the one way through while it is busy]")
    code, out, calls = run("key", "esc", state=FARM, gui="cmd=esc\nsent esc", ARK_GUI_WHILE_BUSY="1")
    check("with the switch: sent", code, 0)
    check("with the switch: the state is not read", "STATE-READ" in calls, False)

    print("\n[busy check fails (state.db broken): refused, not guessed]")
    code, out, calls = run("click", "1", "2", state=b"not a database", gui="cmd=click 1 2\nclicked 1,2")
    check("unanswered busy check: exit 7", code, 7)
    check("says it could not ask", "问不到游戏机忙不忙" in out, True)

    print("\n[busy for something the old farm-only check never saw: a make-up's narrowed master]")
    nd = FAKE / "case-narrow2" / "state" / "essence"; nd.mkdir(parents=True); (nd / "narrow.json").write_text("{}", encoding="utf-8")
    code, out, calls, _ = run_iso("narrow2", "key", "esc", state={"queues": {}}, gui="x")
    check("master narrowed by a make-up: refused, the reason said", (code, "母本还没改回" in out), (7, True))

    print("\n[no farm: input goes through as before]")
    # Logged: this call is also the first of the three action-log lines read further down.
    code, out, calls = run("key", "esc", state={"queues": {}}, gui="cmd=esc\nsent esc", log="1")
    check("no farm: exit 0", code, 0)
    check("no farm: the task ran", "schtasks" in calls, True)

    print("\n[a farm whose end has passed: no resume order offered]")
    old = {"queues": {"echo_farm": {**FARM["queues"]["echo_farm"], "until": "2020-01-01 08:30"}}}
    code, out, calls = run("key", "esc", state=old, gui="x")
    check("still refused while the record is there", code, 7)
    check("no resume order for a past end", '"action": "echo_farm"' in out, False)

    print("\n[launch: the wait covers the machine's own wait for the game window]")
    code, out, calls = run("launch", state={"queues": {}}, gui=None, ARK_GUI_POLL="999")
    waited = re.search(r"等了 (\d+) 秒", out)
    ps1 = pushed_ps1()     # what a bare launch pushes; also read below, after the launch with arguments
    bare_cmd = (FAKE / "pushed-ark-gui-cmd.txt").read_text(encoding="utf-8")
    check("no result: exit 3", code, 3)
    m = re.search(r"\.TotalSeconds -lt (\d+)\)", ps1)   # the launch wuwa wait loop
    check("the machine waits a stated number of seconds", m is not None, True)
    check("the budget is longer than that wait plus start-up",
          bool(waited and m and int(waited.group(1)) >= int(m.group(1)) + 30), True)
    check("no placeholder left in what was pushed", re.search(r"__[A-Z_]+__", ps1), None)
    check("launch wuwa passes a quality pack", "$extra = @(\"-krqlv=$pkg\") + $extra" in ps1, True)
    check("Client-Win64-Shipping.exe is refused", "别直接起 Client-Win64-Shipping.exe" in ps1, True)
    code, out, _ = run("key", "esc", state={"queues": {}}, gui=None, ARK_GUI_POLL="999")
    check("other actions keep their budget (35 s for one key)", re.search(r"等了 (\d+) 秒", out).group(1), "35")

    print("\n[ERR from the machine is a failure, the screenshot still comes back]")
    code, out, _ = run("key", "esc", state={"queues": {}},
                       gui="cmd=esc\nproc=Client-Win64-Shipping\nERR 进程 Client-Win64-Shipping 不在，按键跳过\nshot 1920x1080")
    check("ERR: exit 6", code, 6)
    check("ERR: the picture was fetched", len(list((FAKE / "tmp").glob("wingui-*.png"))), 1)

    print("\n[every call leaves one line in the action log]")
    run("seq", "focus\nwait 100", state={"queues": {}}, gui="cmd=focus\nfocus only", log="1")
    run("shot", state=FARM, gui="cmd=shot\nshot", log="1")
    lines = LOG.read_text(encoding="utf-8").splitlines()
    check("one line per call, a newline in the argument included", len(lines), 3)
    check("script and arguments in it", [ln.split("\t")[1:3] for ln in lines],
          [["wingui.sh", "key esc"], ["wingui.sh", "seq focus wait 100"], ["wingui.sh", "shot"]])

    print("\n[wingui with no action is a shot: let through while it farms]")
    code, out, calls = run(state=FARM, gui="cmd=shot\nshot 1920x1080")
    check("bare wingui.sh: exit 0", code, 0)
    check("bare wingui.sh: no state read", "STATE-READ" in calls, False)

    print("\n[state shapes: no farm record, an empty one, no state.db, a broken state.db]")
    shape_specs = [
        ("sh0", "echo_farm null", {"queues": {"echo_farm": None}}, "cmd=esc\nsent esc", 0),
        ("sh1", "echo_farm {}", {"queues": {"echo_farm": {}}}, "cmd=esc\nsent esc", 0),
        ("sh2", "no queues", {}, "cmd=esc\nsent esc", 0),
        # 没有状态库＝中继没记着任何活；在不在跑由 AUTO-MAS / 进程判，和关机守卫一样
        ("sh3", "no state.db", None, "cmd=esc\nsent esc", 0),
        ("sh4", "broken state.db", b"{not a database", None, 7),
    ]
    shape_rcs = run_pooled(lambda s: run_iso(s[0], "key", "esc", state=s[2], gui=s[3])[0], shape_specs, max_workers=5)
    for (_t, label, _st, _g, want), got_rc in zip(shape_specs, shape_rcs, strict=True):
        check(f"{label}: {'input goes through' if want == 0 else 'refused'}", got_rc, want)

    print("\n[launch keeps every argument after the action, quoted or not]")
    run("launch", "wuwa", "--", "-krqlv=sd", state={"queues": {}}, gui="cmd=launch\nERR x")
    check("unquoted arguments all reach the machine", (FAKE / "pushed-ark-gui-cmd.txt").read_text(encoding="utf-8"),
          "launch wuwa -- -krqlv=sd")
    check("no argument is wuwa", bare_cmd, "launch wuwa")
    check("a crash box that will not close stops the launch", "ERR 残留的崩溃弹窗关不掉" in ps1, True)
    after_close = ps1[ps1.index("Start-Sleep -Seconds 3"):ps1.index("$left = @(Find-CrashBoxes)")]
    check("after WM_CLOSE the game is ended by the list taken before (its box is gone by then)",
          ("foreach ($b in $boxes)" in after_close, "Find-CrashBoxes" in after_close,
           "Get-Process -Id $b.Id" in after_close), (True, False, True))
    check("a throw in the launch branch becomes an ERR line", "ERR 起鸣潮这段出错了" in ps1, True)
    check("the game window needs a title", "$p.MainWindowTitle -and $p.MainWindowTitle -notmatch $crash" in ps1, True)
    code, out, _ = run("key", "esc", state={"queues": {}}, gui="cmd=esc\nERRATIC is not an error line\nsent esc")
    check("only a line starting with 'ERR ' counts", code, 0)

    print("\n[the log never breaks or talks to its caller]")
    DRV = FAKE / "drv"
    DRV.mkdir()
    driver = DRV / "adbdo.sh"     # named so: adbdo.sh text is masked whole
    driver.write_text("#!/bin/bash\nset -euo pipefail\n"
                      f". '{MAC / 'lib' / 'mac-action-log.sh'}'\n"
                      'ark_action_log "$@"\necho survived\n', encoding="utf-8")
    ALOG = FAKE / "drv.log"
    ALOG.write_text("", encoding="utf-8")
    ALOG.chmod(0o644)

    def drive(*args, env_extra=None, drop=()):
        e = {**os.environ, "PATH": f"{PY_DIR}:{os.environ['PATH']}", "ARK_ACTION_LOG": str(ALOG),
             "LC_CTYPE": "UTF-8", **(env_extra or {})}
        for k in drop:
            e.pop(k, None)
        r = subprocess.run(["/bin/bash", str(driver), *args], capture_output=True, env=e, timeout=30)
        return r.returncode, r.stdout, r.stderr

    rc, so, se = drive(b"ab\xff\xfecd")
    check("a non-UTF-8 argument: caller goes on", (rc, so), (0, b"survived\n"))
    check("...and says nothing on stderr", se, b"")
    # A log whose parent is a regular file: mkdir -p fails (ENOTDIR), nothing can be written.
    rc, so, se = drive("x", env_extra={"ARK_ACTION_LOG": str(ALOG / "x.log")})
    check("an unwritable log: caller goes on", (rc, so, se), (0, b"survived\n", b""))
    check("an unwritable log: nothing created", (ALOG / "x.log").exists() or not ALOG.is_file(), False)
    rc, so, _ = drive("x", drop=("HOME", "ARK_ACTION_LOG"))
    check("no HOME and no ARK_ACTION_LOG: caller goes on", (rc, so), (0, b"survived\n"))
    rc, so, _ = drive("WECOM_SECRET=abcdef123456", "password=hunter2xyz", "token=tok_9876543",
                      'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig')
    check("stdout is the caller's own only", so, b"survived\n")
    rc, so, _ = drive("text", "834221")
    text = ALOG.read_text(encoding="utf-8")
    for secret in ("abcdef123456", "hunter2xyz", "tok_9876543", "eyJhbGciOiJIUzI1NiJ9", "834221"):
        check(f"{secret[:6]}... not in the log", secret in text, False)
    check("masked, not dropped", text.count("<已隐藏>") >= 5, True)
    check("the log is 0600 (it was 0644)", oct(ALOG.stat().st_mode & 0o777), "0o600")
    check("one line per call so far", len(text.splitlines()), 3)
    for args in (("seq", "tap 1 2", "text 559013", "shot"), ("raw", "shell", "input", "text", "771942"),
                 ("seq", "tap 5 6; text 330187; key 4"), ("ARK_PHONE_PIN=246813", "pin: 135792")):
        drive(*args)
    text = ALOG.read_text(encoding="utf-8")
    for secret in ("559013", "771942", "330187", "246813", "135792"):
        check(f"seq / raw text step and PIN {secret} not in the log", secret in text, False)
    check("the steps around a masked text step stay readable",
          ("seq tap 1 2 text <已隐藏>" in text, "text <已隐藏>; key 4" in text), (True, True))
    sys.path.insert(0, str(MAC))
    import redact as _redact
    check("redact.py masks numeric values under secret keys (a PIN is an int in JSON), never booleans",
          _redact.walk({"pin": 1234, "token": 99, "PhonePin": 4321, "enabled": True, "count": 5}),
          {"pin": _redact.MASK, "token": _redact.MASK, "PhonePin": _redact.MASK, "enabled": True, "count": 5})
    check("pin is matched as a word: mapping / shipping / ping / typing are not secrets",
          [_redact.is_secret_key(k) for k in ("ARK_PHONE_PIN", "pinCode", "lockPin", "mapping", "Client-Win64-Shipping",
                                             "ping", "typing", "pinned")],
          [True, True, True, False, False, False, False, False])

    print("\n[fail closed: no redact.py, or no python3, and the arguments are not written]")
    BARE = FAKE / "bare-lib"
    BARE.mkdir()
    (BARE / "mac-action-log.sh").write_text((MAC / "lib" / "mac-action-log.sh").read_text(encoding="utf-8"),
                                            encoding="utf-8")      # no ../redact.py next to it
    bare_drv = DRV / "bare.sh"
    bare_drv.write_text("#!/bin/bash\nset -euo pipefail\n"
                        f". '{BARE / 'mac-action-log.sh'}'\n"
                        'ark_action_log "$@"\necho survived\n', encoding="utf-8")
    BLOG = FAKE / "bare.log"
    r = subprocess.run(["/bin/bash", str(bare_drv), "password=hunter2xyz"], capture_output=True,
                       env={**os.environ, "ARK_ACTION_LOG": str(BLOG)}, timeout=30)
    check("no redact.py: caller goes on", (r.returncode, r.stdout), (0, b"survived\n"))
    check("no redact.py: no argument written", ("hunter2xyz" in BLOG.read_text(encoding="utf-8"),
                                                "找不到 redact.py" in BLOG.read_text(encoding="utf-8")), (False, True))
    NOPY = FAKE / "nopy-bin"
    NOPY.mkdir()
    for tool in ("basename", "dirname", "ps", "tr", "date", "mkdir", "chmod"):
        for d in ("/bin", "/usr/bin"):
            if Path(d, tool).exists():
                (NOPY / tool).symlink_to(Path(d, tool))
                break
    PLOG = FAKE / "nopy.log"
    r = subprocess.run(["/bin/bash", str(driver), "password=hunter2xyz"], capture_output=True,
                       env={"PATH": str(NOPY), "HOME": str(FAKE), "ARK_ACTION_LOG": str(PLOG)}, timeout=30)
    check("no python3: caller goes on", (r.returncode, r.stdout), (0, b"survived\n"))
    check("no python3: no argument written", ("hunter2xyz" in PLOG.read_text(encoding="utf-8"),
                                              "脱敏没跑成" in PLOG.read_text(encoding="utf-8")), (False, True))

    print("\n[a copy of wingui.sh without lib/host_env.sh refuses: it no longer guesses the machine]")
    ALONE = FAKE / "alone"
    ALONE.mkdir()
    (ALONE / "wingui.sh").write_text(WINGUI.read_text(encoding="utf-8"), encoding="utf-8")
    for name in ("calls", "gui.txt"):
        (FAKE / name).unlink(missing_ok=True)
    (FAKE / "gui.txt").write_text("cmd=shot\nshot", encoding="utf-8")
    r = subprocess.run(["bash", str(ALONE / "wingui.sh"), "shot"], capture_output=True, env=env_for(), timeout=60)
    check("no lib next to it: exit 1, nothing sent, says where the address lives",
          (r.returncode, (FAKE / "calls").exists(), "唯一出处" in r.stderr.decode("utf-8", "replace")), (1, False, True))

    print("\n[the old result is deleted and the task really started before any result is read]")
    try:
        (FAKE / "start.txt").write_text("STALE\n", encoding="utf-8")
        code, out, calls = run("shot", state=None, gui="cmd=shot\nold shot from last time")
        check("old ark-gui.txt / png could not be deleted: exit 3, the old result is never read",
              (code, "删不掉" in out, "type C:" in calls, "old shot from last time" in out), (3, True, False, False))
        (FAKE / "start.txt").write_text("", encoding="utf-8")
        code, out, calls = run("shot", state=None, gui="cmd=shot\nold shot from last time")
        check("schtasks create/run failed (no STARTED): exit 3, nothing read",
              (code, "没建起来" in out, "old shot from last time" in out), (3, True, False))
    finally:
        (FAKE / "start.txt").unlink(missing_ok=True)
    code, out, calls = run("shot", state=None, gui="cmd=shot\nshot")
    start_line = next((ln for ln in calls.splitlines() if "schtasks /create" in ln), "")
    check("the delete comes first, then a check that both files are gone, and create && run && STARTED",
          (start_line.index("del /f /q") < start_line.index("if exist") < start_line.index("schtasks /create"),
           "/f >nul 2>&1      && schtasks /run /tn ark-gui >nul 2>&1 && echo STARTED" in start_line), (True, True))

    print("\n[the entry scripts that drive the machine all log]")
    check("the shared log file exists", (MAC / "lib" / "mac-action-log.sh").is_file(), True)
    for name in ("wingui.sh", "winps.sh", "winrun.sh", "order-now.sh", "order.sh", "run-one.sh",
                 "estop.sh", "okww-task.sh", "adbdo.sh", "deploy-relay.sh"):
        text = (MAC / name).read_text(encoding="utf-8")
        check(f"{name} logs its calls", "lib/mac-action-log.sh" in text and "ark_action_log" in text, True)
    for name in ("wingui.sh", "okww-task.sh"):
        text = (MAC / name).read_text(encoding="utf-8")
        check(f"{name} takes the machine's address only from lib/host_env.sh (no bare ARK_HOST:? left)",
              ('. "$ARK_HOST_ENV_LIB"' in text, 'HOST="$ARK_GAME_HOST"' in text, "ARK_HOST:?" in text), (True, True, False))
    okww = (MAC / "okww-task.sh").read_text(encoding="utf-8")
    check("okww-task.sh: STARTED only after schtasks /create && /run both succeed, and it is checked",
          (bool(re.search(r"/it /f >nul 2>&1\s*\\\s*&& schtasks /run /tn ark-okww >nul 2>&1 && echo STARTED", okww)),
           "*STARTED*) ;;" in okww), (True, True))


if __name__ == "__main__":
    sys.exit(run_parts([_part_order_now_confirmed, _part_order_push_main, _part_deploy_pkg_bash32, _part_deploy_smoke_gate,
                       _part_wingui_guards]))
