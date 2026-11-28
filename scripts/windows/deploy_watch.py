"""Deploy watch and rollback: deploy-relay.sh runs this on the game machine.

2026-10-10 16:27 a deploy (v20261010082756) put a relay on the machine that
crashed pythonservice.exe a few seconds after every start: 17 restarts in five
minutes, until someone looked. The deploy script had printed green - files,
hashes, RUNNING and the smoke import were all fine, because each restart came
up RUNNING first. And from 16:14 the boot self-check had been red and the keeper
had no handle on AUTO-MAS, also without the deploy noticing. The rule since
(验收, 10-10 17:3x): after a restart, watch the relay for two minutes; a restart,
a self-check that is not all green, or no 「已挂上 AUTO-MAS 进程句柄」 puts the
previous version back by itself and fails the deploy.

Three subcommands:

  snapshot <root> <backup_dir>   the files about to be overwritten (their relative
                                 paths on stdin) and the current code version are
                                 copied to backup_dir; prints "SNAPSHOT <n> <version>"
  restore <root> <backup_dir>    puts them back, deletes the files that were new,
                                 writes the old code version back, clears __pycache__;
                                 prints "RESTORED <n> <version>"
  watch <log> <since> <seconds> <mode> [version] [--root <code root>]
                                 mode "deploy": the three conditions above;
                                 mode "rollback": one start, no restart, and the
                                 relay names `version` as its code version.
                                 `since` is the machine-local time just before
                                 the service was started ("YYYY-MM-DD HH:MM:SS").
                                 `--root`: the code that was just started; while its
                                 boot pre-update runs, the handle line may come up to
                                 that code's preupdate.worst_case_seconds() later.
                                 Prints one line per milestone and a last line
                                 "WATCH_OK ..." or "WATCH_FAIL <why>"; exit 0 / 1.

Read-only apart from the two copy steps: it never starts a queue or spends stamina.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SERVICE = "ark-relay"
DISPLAY_NAME = "Ark Relay"            # service.py _svc_display_name_ starts with it
POLL_S = 2.0
# How long the relay must stay up before the watch passes. Measured, not picked: the relay.log
# starts on the machine (687 since 08-16, read 10-11 19:17) hold one crash loop, 10-10 16:28,
# 16 restarts 17-22 s apart; no other run of 3+ restarts under 120 s apart exists. So no restart
# within the longest gap (22 s) plus one poll means that kind of crash did not happen. The old
# flat 120 s (验收 10-10 17:3x) had no measurement behind it and made every deploy sit idle.
CRASH_GAP_S = 22
QUIET_S = CRASH_GAP_S + POLL_S
# The installed relay (packaging/ark-relay.iss) is no service: it is a program in the
# logon session that holds this mutex while it runs (relay/app_main.py). `watch ... --pkg`
# reads "running" from the mutex; a restart still shows as a second 「服务模式启动」 line.
PKG = False
PKG_MUTEX = "Global\\ArkRelayMain"
TAIL_BYTES = 2_000_000

BOOT = "服务模式启动"
SELFCHECK_FAIL = "开机自检 ✗"
SELFCHECK_OK = re.compile(r"开机自检 \d+ 项全部成立")
HANDLE = "已挂上 AUTO-MAS 进程句柄"
# The boot pre-update's lines (relay/ark_relay/features/preupdate: every line starts so).
PREUPDATE = "预更新："
VERSION = re.compile(r"中继代码版本 (\S+)")
# 优先解析带年份完整 ISO-8601 时间戳，同时向后兼容历史无年份 MM-DD HH:MM:SS 日志行
_TS_FULL = re.compile(r"^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d):(\d\d)")
_TS_SHORT = re.compile(r"^(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d) ")
_TS = re.compile(r"^(?:(\d{4})-)?(\d\d)-(\d\d)[ T](\d\d):(\d\d):(\d\d)")


# ---------- judging (pure, tested on the Mac) ----------

def _resolve_short_year(mo: int, d: int, h: int, mi: int, s: int, ref: datetime,
                        future_horizon_days: int = 7) -> datetime | None:
    """将无年份旧行 MM-DD HH:MM:SS 相对 since 正确推算跨年年份（12-31 → 01-01 零误判、零误回滚；兼容 tz-aware ref）。"""
    ref_naive = ref.replace(tzinfo=None)
    horizon = ref_naive + timedelta(days=future_horizon_days)
    cands: list[datetime] = []
    for y in (ref_naive.year - 1, ref_naive.year, ref_naive.year + 1):
        try:
            cands.append(datetime(y, mo, d, h, mi, s))
        except ValueError:
            continue
    if not cands:
        return None
    le_horizon = [c for c in cands if c <= horizon]
    return max(le_horizon) if le_horizon else min(cands)


def parse_line_ts(line: str, ref: datetime) -> datetime | None:
    """解析单行 relay.log 时间戳：带年份行直读精确年份，旧无年份行按跨年推算。"""
    if m := _TS_FULL.match(line):
        y, mo, d, h, mi, s = (int(g) for g in m.groups())
        try:
            return datetime(y, mo, d, h, mi, s)
        except ValueError:
            return None
    if m := _TS_SHORT.match(line):
        mo, d, h, mi, s = (int(g) for g in m.groups())
        return _resolve_short_year(mo, d, h, mi, s, ref)
    return None


def lines_since(text: str, since: datetime) -> list[str]:
    """返回 relay.log 中时刻 >= since 的行（支持带年份 ISO-8601 与旧无年份跨年行；兼容 tz-aware since；续行跟随上一行）。"""
    since_naive = since.replace(tzinfo=None)
    out, keep = [], False
    for line in text.splitlines():
        has_stamp = bool(_TS_FULL.match(line) or _TS_SHORT.match(line))
        if has_stamp:
            at = parse_line_ts(line, since_naive)
            if at is None:
                keep = False
                continue
            keep = at >= since_naive
        if keep:
            out.append(line)
    return out


def preupdate_cap_s(root: "str | Path | None") -> tuple[float, str]:
    """(seconds, why): how much longer than `total` the handle line may take while the
    boot pre-update runs - the started code's own preupdate.worst_case_seconds().

    The handle line is logged only once the main loop starts, after every boot stage
    (relay/ark_relay/features/automas_keeper.py), and the pre-update runs before it once a
    day. 2026-10-16 02:33 a deploy restart was the day's first boot: AUTO-MAS really
    updated (72 s), OK-WW took its 45 s minimum, the 120 s watch failed, the rollback's
    stop hard-exited the relay mid pre-update, and the old version ran the pre-update
    again. (0, why) when the code cannot be read: the watch then judges as before."""
    if not root:
        return 0.0, "没给中继代码目录"
    try:
        sys.path.insert(0, str(root))
        from ark_relay.features import preupdate  # noqa: PLC0415 - the machine's own copy
        return float(preupdate.worst_case_seconds()), ""
    except Exception as exc:  # noqa: BLE001 - an unreadable cap must not cost the watch itself
        return 0.0, f"{type(exc).__name__}: {exc}"


def judge(lines: list[str], *, pids: list[int], states: list[str], events: list[str],
          elapsed: float, total: float, mode: str = "deploy", version: str = "",
          preupdate_cap: float = 0.0) -> tuple[str, str]:
    """("ok" | "fail" | "wait", why). Fails as soon as something is wrong; "ok" once every
    condition is met and QUIET_S has passed without a restart. `total` is only the cap for
    waiting on the lines that are still missing. In mode deploy, when the handle line is
    the only one missing and the boot pre-update has started, it is waited for up to
    `total + preupdate_cap` (preupdate_cap_s); a restart, a crash event, a new PID or a
    self-check ✗ still fail at once."""
    boots = sum(BOOT in ln for ln in lines)
    if boots > 1:
        return "fail", f"中继启动后又重启了（{boots} 次「{BOOT}」）"
    if events:
        return "fail", events[0] if events[0].startswith("系统日志读不到") else f"系统日志记下中继意外退出：{events[0]}"
    seen = [p for p in pids if p]
    if len(set(seen)) > 1:
        return "fail", f"中继的进程号变了（{' → '.join(str(p) for p in dict.fromkeys(seen))}），中间重启过"
    if states and states[-1] != "RUNNING" and elapsed > 5:
        return "fail", f"服务不在运行（{states[-1]}）"
    if mode == "deploy":
        for ln in lines:
            if SELFCHECK_FAIL in ln:
                return "fail", f"开机自检有项不成立：{ln.split(SELFCHECK_FAIL, 1)[1].strip()}"
        need = []
        if not boots:
            need.append(f"「{BOOT}」")
        if not any(SELFCHECK_OK.search(ln) for ln in lines):
            need.append("「开机自检 N 项全部成立」")
        if not any(HANDLE in ln for ln in lines):
            need.append(f"「{HANDLE}」")
    else:
        got = [m.group(1) for ln in lines for m in [VERSION.search(ln)] if m]
        # The log says "v20261010083249", state/code-version.txt "20261010083249"
        # (the deploy drill of 10-10 17:59 failed a good rollback on that).
        if got and version and got[-1].lstrip("v") != version.lstrip("v"):
            return "fail", f"起来的是 {got[-1]}，不是要退回的 {version}"
        need = [] if got else ["「中继代码版本」那一行"]
    if not need and elapsed >= QUIET_S:
        return "ok", f"{int(elapsed)} 秒内没有重启（实测崩溃后最迟 {CRASH_GAP_S} 秒就重启）" + (
            "，开机自检全过，已挂上调度程序句柄" if mode == "deploy" else f"，起来的是 {version}")
    if elapsed < total:
        return "wait", "、".join(need)
    if (mode == "deploy" and need == [f"「{HANDLE}」"] and preupdate_cap > 0
            and any(PREUPDATE in ln for ln in lines)):
        if elapsed < total + preupdate_cap:
            return "wait", f"「{HANDLE}」（开机预更新还在跑，它跑完中继才挂句柄）"
        return "fail", (f"{int(total + preupdate_cap)} 秒内没等到 「{HANDLE}」"
                        f"（开机预更新最长 {int(preupdate_cap)} 秒，已超过）")
    if need:
        return "fail", f"{int(total)} 秒内没等到 " + "、".join(need)
    return "ok", f"{int(total)} 秒内没有重启" + ("，开机自检全过，已挂上调度程序句柄" if mode == "deploy"
                                               else f"，起来的是 {version}")


# ---------- reading the machine ----------

def _pkg_running() -> tuple[int, str]:
    """(0, RUNNING | STOPPED) from the installed relay's mutex; no PID (the log's boot
    lines catch a restart). Run with the package's Python, which has pywin32."""
    import pywintypes  # noqa: PLC0415
    import win32api  # noqa: PLC0415
    import win32event  # noqa: PLC0415
    try:
        win32api.CloseHandle(win32event.OpenMutex(0x00100000, False, PKG_MUTEX))  # SYNCHRONIZE
        return 0, "RUNNING"
    except pywintypes.error as exc:
        # Access denied: the mutex exists, held by an elevated process (the relay runs
        # with highest privileges) - running, as the phone page and estop.sh read it.
        return 0, "RUNNING" if exc.winerror == 5 else "STOPPED"


def _service() -> tuple[int, str]:
    if PKG:
        return _pkg_running()
    try:
        out = subprocess.run(["sc", "queryex", SERVICE], capture_output=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return 0, "UNKNOWN"
    text = out.decode("utf-8", errors="replace")
    pid = re.search(r"PID\s*:\s*(\d+)", text)
    state = re.search(r"STATE\s*:\s*\d+\s+(\w+)", text)
    return (int(pid.group(1)) if pid else 0), (state.group(1) if state else "UNKNOWN")


def _crash_events(since: datetime) -> list[str]:
    """Service Control Manager 7031 / 7034 (a service terminated unexpectedly) about
    the relay since `since`."""
    if PKG:
        return []                       # not a service: the SCM logs nothing about it
    utc = datetime.fromtimestamp(since.timestamp(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    q = (f"*[System[(EventID=7031 or EventID=7034) and TimeCreated[@SystemTime>='{utc}']]]")
    try:
        out = subprocess.run(["wevtutil", "qe", "System", f"/q:{q}", "/f:xml"],
                             capture_output=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        # Unread is not "no crash": the watch fails rather than pass blind.
        return [f"系统日志读不到（{type(exc).__name__}），判不了中继有没有意外退出"]
    text = out.decode("utf-8", errors="replace")
    found = []
    for ev in re.findall(r"<Event .*?</Event>", text, flags=re.S):
        if DISPLAY_NAME.lower() in ev.lower() or f">{SERVICE}<" in ev:
            eid = re.search(r"<EventID[^>]*>(\d+)</EventID>", ev)
            at = re.search(r"SystemTime='([^']+)'", ev)
            found.append(f"事件 {eid.group(1) if eid else '?'}（{at.group(1)[:19] if at else '?'} UTC）")
    return found


def _tail(log: str) -> str:
    try:
        with open(log, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def watch(log: str, since_s: str, total: float, mode: str, version: str = "",
          root: "str | None" = None) -> int:
    since = datetime.strptime(since_s, "%Y-%m-%d %H:%M:%S")
    cap, cap_why = preupdate_cap_s(root) if mode == "deploy" else (0.0, "")
    if mode == "deploy":
        print(f"  开机预更新在跑时，句柄最多再多等 {int(cap)} 秒" if cap else
              f"  读不到中继的预更新时长（{cap_why}），预更新在跑也只等 {int(total)} 秒", flush=True)
    t0 = time.monotonic()
    pids, states, said = [], [], set()
    while True:
        elapsed = time.monotonic() - t0
        pid, state = _service()
        pids.append(pid)
        states.append(state)
        lines = lines_since(_tail(log), since)
        for ln in lines:
            for key in (BOOT, HANDLE, "中继代码版本", PREUPDATE) if mode == "deploy" else (BOOT, "中继代码版本"):
                if key in ln and key not in said:
                    said.add(key)
                    print(f"  {ln[:120]}", flush=True)
            if SELFCHECK_OK.search(ln) and "selfcheck" not in said:
                said.add("selfcheck")
                print(f"  {ln[:120]}", flush=True)
        verdict, why = judge(lines, pids=pids, states=states, events=_crash_events(since),
                             elapsed=elapsed, total=total, mode=mode, version=version,
                             preupdate_cap=cap)
        if verdict == "ok":
            print(f"WATCH_OK {why}", flush=True)
            return 0
        if verdict == "fail":
            print(f"WATCH_FAIL {why}", flush=True)
            return 1
        time.sleep(POLL_S)


# ---------- snapshot / restore ----------

def _code_version(root: Path):
    sys.path.insert(0, str(root))
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415 - the machine's own copy
    return StateStore(root / "state")


def snapshot(root: Path, backup: Path, rels: list[str], version: str) -> dict:
    if backup.exists():
        shutil.rmtree(backup)
    (backup / "files").mkdir(parents=True)
    kept, new = [], []
    for rel in rels:
        src = root / rel
        if src.is_file():
            dst = backup / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            kept.append(rel)
        else:
            new.append(rel)
    info = {"kept": kept, "new": new, "code_version": version}
    (backup / "snapshot.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    return info


def restore(root: Path, backup: Path) -> dict:
    info = json.loads((backup / "snapshot.json").read_text(encoding="utf-8"))
    for rel in info["kept"]:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup / "files" / rel, dst)
    for rel in info["new"]:
        (root / rel).unlink(missing_ok=True)
    for cache in root.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    return info


def main(argv: list[str]) -> int:
    global PKG  # noqa: PLW0603
    if "--pkg" in argv:
        PKG = True
        argv = [a for a in argv if a != "--pkg"]
    root = None
    if "--root" in argv:
        i = argv.index("--root")
        root = argv[i + 1] if i + 1 < len(argv) else None
        argv = argv[:i] + argv[i + 2:]
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "snapshot":
        root, backup = Path(argv[2]), Path(argv[3])
        rels = [ln.strip() for ln in sys.stdin.read().split() if ln.strip()]
        version = _code_version(root).get("versions", "code", "") or ""
        info = snapshot(root, backup, rels, version)
        print(f"SNAPSHOT {len(info['kept'])} {version or '-'}")
        return 0
    if cmd == "restore":
        root, backup = Path(argv[2]), Path(argv[3])
        info = restore(root, backup)
        if info["code_version"]:
            _code_version(root).set("versions", "code", info["code_version"])
        print(f"RESTORED {len(info['kept'])} {info['code_version'] or '-'}")
        return 0
    if cmd == "watch":
        return watch(argv[2], argv[3], float(argv[4]), argv[5], argv[6] if len(argv) > 6 else "", root)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
