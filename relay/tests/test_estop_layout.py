"""estop.sh installed-relay layout, cross-reboot hardlock, and queue-timer tests."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from _parts import check, run_parts, stage_mac_script, tmpdir

PRIO_DARWIN_PROCESS = getattr(os, "PRIO_DARWIN_PROCESS", 4)


def _wait_not_background() -> None:
    """Hold each pooled start while macOS runs this process at background priority (Game Mode):
    starting programs from there has frozen this Mac's kernel (same rule as scripts/mac/disk-tidy.py)."""
    while sys.platform == "darwin" and os.getpriority(PRIO_DARWIN_PROCESS, 0):
        time.sleep(30)


def _part_estop_layout():
    import re
    import subprocess
    from concurrent.futures import ThreadPoolExecutor

    ROOT = Path(__file__).resolve().parents[2]
    SCRIPT = Path(os.environ["ESTOP_SH"]) if os.environ.get("ESTOP_SH") else stage_mac_script(ROOT, "estop.sh")

    FAKE_SSH = r'''#!/bin/sh
for cmd in "$@"; do :; done
log="$FAKE_LOG"
case "$cmd" in
  *pwsh*-EncodedCommand*)
    b64="${cmd##* }"
    body=$(printf '%s' "$b64" | (base64 -d 2>/dev/null || base64 -D) | iconv -f UTF-16LE -t UTF-8)
    kind="PS"
    ;;
  *)
    body="$cmd"
    kind="RAW"
    ;;
esac
printf '=== %s\n%s\n' "$kind" "$body" >> "$log"
if [ "$kind" = "PS" ]; then
  case "$body" in
    *"'LAYOUT=pkg'"*)
      case "$FAKE_LAYOUT" in
        timeout) printf 'ssh: connect to host 127.0.0.1 port 22: Operation timed out\n' >&2; exit 255 ;;
        pkg) printf 'LAYOUT=pkg\n' ;;
        missing) printf 'LAYOUT=missing\n' ;;
        garbage) printf "pwsh : The term 'pwsh' is not recognized\n" ;;
      esac
      ;;
    *"sc.exe stop ArkRelayWatchdog"*)
      marker="SET"; wd_start="Disabled"; main_task="Disabled"; mas_task="Disabled"
      case "${FAKE_LOCK_FAIL:-}" in
        marker) marker="MISSING" ;;
        wd) wd_start="Automatic" ;;
        main) main_task="Ready" ;;
        mas) mas_task="Ready" ;;
      esac
      printf 'MARKER=%s\r\nWATCHDOG=Stopped\r\nWATCHDOG_START=%s\r\nSTOP_RC=0\r\nMAIN_TASK=%s\r\nMAIN=STOPPED\r\nMAS_TASK=%s\n' \
        "$marker" "$wd_start" "$main_task" "$mas_task"
      ;;
    *"sc.exe start ArkRelayWatchdog"*)
      marker="GONE"; wd="Running"; main_task="Ready"; main_rc=0; mas_task="Ready"
      case "${FAKE_RESTORE_FAIL:-}" in
        marker) marker="LEFT" ;;
        wd) wd="Stopped" ;;
        main) main_task="Disabled" ;;
        run) main_rc=1 ;;
        mas) mas_task="Disabled" ;;
      esac
      printf 'MARKER=%s\r\nMAS_TASK=%s\r\nWATCHDOG=%s\r\nWATCHDOG_START=Automatic\r\nMAIN_RUN_RC=%s\r\nMAIN_TASK=%s\r\nMAIN=RUNNING\n' \
        "$marker" "$mas_task" "$wd" "$main_rc" "$main_task"
      ;;
    *"Write-Output 'NONE'"*)
      [ -n "${FAKE_TIER_FAIL:-}" ] && { printf 'ssh: connect to host 127.0.0.1 port 22: Connection refused\n' >&2; exit 255; }
      printf 'NONE\r\nGONE\r\nTIER_DONE\n'
      ;;
    *"'LIST_DONE'"*)
      [ -n "${FAKE_LIST_FAIL:-}" ] && { printf 'ssh: connect to host 127.0.0.1 port 22: Connection refused\n' >&2; exit 255; }
      [ -n "${FAKE_LEFT:-}" ] && printf '  MAA  pid=4242\r\n'
      printf 'LIST_DONE\r\n'
      ;;
  esac
elif [ "$cmd" = "schtasks /run /tn AUTO-MAS_AutoStart" ] && [ "${FAKE_RESTORE_FAIL:-}" = "masrun" ]; then
  printf 'ERROR: Access is denied.\r\n' >&2
  exit 1
fi
'''

    d = tmpdir()
    b = d / "bin"
    b.mkdir()
    for name, body in (("ssh", FAKE_SSH), ("curl", "#!/bin/sh\nexit 0\n")):
        (b / name).write_text(body, encoding="utf-8")
        (b / name).chmod(0o755)
    os.symlink("/usr/bin/true", b / "sleep")
    env = {**os.environ, "PATH": f"{b}:{Path(sys.executable).parent}:{os.environ['PATH']}", "ARK_HOST": "127.0.0.1",
           "ARK_ACTION_LOG": os.devnull}

    def run(layout: str, *args: str, **extra_env: str) -> tuple[int, str, list[tuple[str, str]]]:
        """(rc, output, [(kind, command)] the script sent over ssh, in order)."""
        # One log per distinct call: the calls run side by side.
        log = d / ("-".join(["ssh", layout, *(a.strip("-") for a in args),
                             *(f"{k}={v}" for k, v in extra_env.items())]) + ".log")
        log.unlink(missing_ok=True)
        _wait_not_background()
        r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, timeout=90,
                           env={**env, "FAKE_LOG": str(log), "FAKE_LAYOUT": layout, **extra_env})
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        sent = []
        if log.exists():
            for chunk in log.read_text(encoding="utf-8").split("=== ")[1:]:
                kind, _, body = chunk.partition("\n")
                sent.append((kind, body.strip()))
        return r.returncode, out, sent

    def pkg(sent, verb):
        """Where the installed relay was stopped / started (PS_PKG_STOP / PS_PKG_START)."""
        return [i for i, (k, b) in enumerate(sent) if k == "PS" and f"sc.exe {verb} ArkRelayWatchdog" in b]

    def no_old_service(sent):
        """Nothing sent mentions the old service ark-relay (deleted 10-11); the data folder C:\\ProgramData\\ark-relay is not it."""
        return [b[:80] for _, b in sent if "Get-Service ark-relay" in b or "sc.exe stop ark-relay" in b
                or re.search(r"\bsc (config|start|stop|query) ark-relay", b)]

    def first_kill(sent):
        """Index of the first kill tier (mk_kill_tier; PS_PKG_STOP has a Stop-Process of its own)."""
        return next((i for i, (k, b) in enumerate(sent) if k == "PS" and "Write-Output 'NONE'" in b), None)

    RESTORE_FAILS = (("marker", "急停标记 watchdog-stopped.txt 没删掉"),
                     ("wd", "看门服务没起来"),
                     ("main", "中继计划任务 \\ArkRelay\\main 未恢复启用"),
                     ("run", "schtasks /run \\ArkRelay\\main 返回 1"),
                     ("mas", "AUTO-MAS_AutoStart 计划任务未恢复启用"),
                     ("masrun", "schtasks /run /tn AUTO-MAS_AutoStart 失败：ERROR: Access is denied."))

    with ThreadPoolExecutor(max_workers=8) as pool:
        # Every run up to the queue-timer server below is independent of the others: all of them
        # start at once, and each is checked in turn when its .result() (run()'s answer) is in.
        def go(layout: str, *args: str, **extra_env: str):
            return pool.submit(run, layout, *args, **extra_env)

        R = {(layout, a): go(layout, a) for layout in ("timeout", "garbage", "pkg", "missing")
             for a in ("--keep-queue", "--restore")}
        R.update({("lock", w): go("pkg", "--keep-queue", FAKE_LOCK_FAIL=w) for w in ("marker", "wd", "main", "mas")})
        R.update({("restore", w): go("pkg", "--restore", FAKE_RESTORE_FAIL=w) for w, _ in RESTORE_FAILS})
        R["list fail"] = go("pkg", "--keep-queue", FAKE_LIST_FAIL="1")
        R["--list fail"] = go("pkg", "--list", FAKE_LIST_FAIL="1")
        R["left"] = go("pkg", "--keep-queue", FAKE_LEFT="1")
        R["tier fail"] = go("pkg", "--keep-queue", FAKE_TIER_FAIL="1")
        R["queue off fail"] = go("pkg", ARK_MAS_PORT="1")

        for layout, why in (("timeout", "the layout question timed out"),
                            ("garbage", "the layout question came back without a LAYOUT line")):
            print(f"\n[{why}: stop the installed relay (watchdog, then the task), before AUTO-MAS is killed]")
            rc, out, sent = R[layout, "--keep-queue"].result()
            check("stop exits 0", rc, 0)
            stops = pkg(sent, "stop")
            check("installed-relay stop was sent", len(stops), 1)
            kill = first_kill(sent)
            check("it went before the first kill", bool(stops) and kill is not None and stops[0] < kill, True)
            check("nothing sent touches the old service", no_old_service(sent), [])
            check("says the layout was not known", "没问到机器上中继装没装" in out, True)
            check("says it stopped the installed one", "按安装版停" in out, True)
            check("reports the relay stopped", "[中继] 已确认停止" in out, True)

            print(f"\n[{why}, --restore: start the installed relay, not the old service]")
            rc, out, sent = R[layout, "--restore"].result()
            check("installed-relay start was sent", len(pkg(sent, "start")), 1)
            check("nothing sent touches the old service", no_old_service(sent), [])
            check("reports the relay running", "中继（安装版）已在运行" in out, True)
            check("unknown layout alone is not a failed restore", "恢复没做全" in out, False)

        print("\n[installed layout: cross-reboot hardlock on stop & full restore]")
        rc, out, sent = R["pkg", "--keep-queue"].result()
        check("pkg stop exits 0", rc, 0)
        stops = pkg(sent, "stop")
        check("installed-relay stop was sent", len(stops), 1)
        stop_ps = sent[stops[0]][1]
        check("stop disables ArkRelayWatchdog StartType",
              "Set-Service -Name ArkRelayWatchdog -StartupType Disabled" in stop_ps, True)
        check("stop disables \\ArkRelay\\main scheduled task",
              "Disable-ScheduledTask -TaskPath '\\ArkRelay\\' -TaskName 'main'" in stop_ps, True)
        check("stop disables AUTO-MAS_AutoStart scheduled task",
              "Disable-ScheduledTask -TaskName 'AUTO-MAS_AutoStart'" in stop_ps, True)
        check("stop writes watchdog-stopped.txt estop marker",
              "watchdog-stopped.txt" in stop_ps and "'estop '" in stop_ps, True)
        check("PS_PKG: a registered task or watchdog is the installed relay, disabled or not (estop disables both)",
              "$pkg = [bool]($task -or $wd)" in sent[0][1], True)
        check("nothing sent touches the old service", no_old_service(sent), [])
        check("no unknown-layout warning", "没问到机器上中继装没装" in out, False)
        check("stop reads the estop marker back", "MARKER=" in stop_ps and "[急停标记] watchdog-stopped.txt 已写" in out, True)

        for which in ("marker", "wd", "main", "mas"):
            rc_f, out_f, _ = R["lock", which].result()
            check(f"lock failure ({which}) exits non-zero", rc_f != 0, True)
            check(f"lock failure ({which}) reports incomplete lock", "跨重启硬锁未完全生效" in out_f, True)

        rc, out, sent = R["pkg", "--restore"].result()
        starts = pkg(sent, "start")
        check("--restore starts the installed relay", len(starts), 1)
        start_ps = sent[starts[0]][1]
        check("--restore removes estop marker",
              "Remove-Item -Path 'C:\\ProgramData\\ark-relay\\watchdog-stopped.txt'" in start_ps, True)
        check("--restore sets ArkRelayWatchdog Automatic BEFORE sc.exe start",
              (0 <= start_ps.find("Set-Service -Name ArkRelayWatchdog -StartupType Automatic")
               < start_ps.find("sc.exe start ArkRelayWatchdog")), True)
        check("--restore re-enables \\ArkRelay\\main BEFORE schtasks /run",
              (0 <= start_ps.find("Enable-ScheduledTask -TaskPath '\\ArkRelay\\' -TaskName 'main'")
               < start_ps.find("schtasks.exe /run /tn '\\ArkRelay\\main'")), True)
        check("--restore re-enables AUTO-MAS_AutoStart inside PS_PKG_START before bash runs it",
              "Enable-ScheduledTask -TaskName 'AUTO-MAS_AutoStart'" in start_ps, True)
        check("--restore does not touch the old service", no_old_service(sent), [])
        check("--restore reads the marker back and kicks AUTO-MAS once",
              ("急停标记已删" in out, sent.count(("RAW", "schtasks /run /tn AUTO-MAS_AutoStart"))), (True, 1))
        check("a full restore is not reported as partial", "恢复没做全" in out, False)

        print("\n[--restore: every step that did not come back is a loud failure, not a warning]")
        for which, said in RESTORE_FAILS:
            rc_f, out_f, _ = R["restore", which].result()
            check(f"restore failure ({which}) exits non-zero and says so",
                  (rc_f != 0, said in out_f, "恢复没做全" in out_f), (True, True, True))

        print("\n[the machine has no installed relay at all: stop still locks AUTO-MAS; restore says it cannot]")
        rc, out, sent = R["missing", "--keep-queue"].result()
        check("stop exits 0", rc, 0)
        check("says no installed relay", "机器上没装安装版中继" in out, True)
        check("installed-relay stop still sent (marker + AUTO-MAS_AutoStart lock)", len(pkg(sent, "stop")), 1)
        check("nothing sent touches the old service", no_old_service(sent), [])
        rc, out, sent = R["missing", "--restore"].result()
        check("restore exits non-zero and says it cannot bring the relay back",
              (rc != 0, "安装版中继没装，拉不回来" in out, "恢复没做全" in out), (True, True, True))
        check("nothing sent touches the old service", no_old_service(sent), [])

        print("\n[the final listing is the proof: unreachable is never 「✅ 进程干净了」]")
        rc, out, _ = R["list fail"].result()
        check("final list unreachable: exit 4, no clean claim",
              (rc, "最终确认做不了" in out, "进程干净了" in out), (4, True, False))
        rc, out, _ = R["--list fail"].result()
        check("--list unreachable: exit 4, says it could not ask", (rc, "问不到游戏机上在跑什么" in out), (4, True))
        rc, out, _ = R["left"].result()
        check("something left: exit 1 and listed", (rc, "MAA  pid=4242" in out, "还有残留" in out), (1, True, True))
        rc, out, _ = R["tier fail"].result()
        check("kill tiers unreachable but the final list is clean: 0, and each failed tier is said",
              (rc, out.count("这一层没做成"), "上面有一层没做成" in out), (0, 4, True))
        print("\n[queue timers that could not be turned off fail the stop (AUTO-MAS API refused)]")
        rc, out, _ = R["queue off fail"].result()
        check("QUEUE_OFF failed: exit 1, said loudly", (rc, "队列定时**没能关掉**" in out), (1, True))

        print("\n[queue timers: AUTO-MAS's answer to /api/queue/update and the read-back decide, both ways]")
        import http.server
        import json as _json
        import threading
        mas = {"mode": "ok", "queues": {"q1": {"Info": {"Name": "早班", "TimeEnabled": True}}}}

        class _Mas(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = _json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.path == "/api/queue/get":
                    resp = {"status": "success", "data": mas["queues"]}
                elif self.path == "/api/queue/update" and mas["mode"] == "reject":
                    resp = {"status": "error", "message": "写不进去"}
                elif self.path == "/api/queue/update":
                    mas["queues"][body["queueId"]] = body["data"]
                    resp = {"status": "success"}
                else:
                    resp = {"status": "error"}
                raw = _json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mas)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = {"ARK_MAS_PORT": str(srv.server_address[1])}
        try:
            rc, out, _ = run("pkg", **port)
            check("stop: update accepted and read back off -> 0",
                  (rc, "定时已关（已读回确认）" in out, mas["queues"]["q1"]["Info"]["TimeEnabled"]), (0, True, False))
            mas["mode"] = "reject"
            mas["queues"]["q1"]["Info"]["TimeEnabled"] = True
            rc, out, _ = run("pkg", **port)
            check("stop: update refused -> exit 1, the queue named", (rc, "早班（写不进去）" in out), (1, True))
            mas["queues"]["q1"]["Info"]["TimeEnabled"] = False
            rc, out, _ = run("pkg", "--restore", **port)
            check("restore: update refused -> non-zero, the queue named",
                  (rc != 0, "这些队列定时没恢复" in out, "早班（写不进去）" in out), (True, True, True))
            mas["mode"] = "ok"
            rc, out, _ = run("pkg", "--restore", **port)
            check("restore: accepted and read back on -> 0", (rc, mas["queues"]["q1"]["Info"]["TimeEnabled"]), (0, True))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    sys.exit(run_parts([_part_estop_layout]))
