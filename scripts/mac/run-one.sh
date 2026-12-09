#!/usr/bin/env bash
# 手动跑任务的唯一入口。内含派发闸门 + 派发后 75 秒自动首查。
#
#   run-one.sh status            # 现在在跑什么
#   run-one.sh stop              # 按正确顺序停干净（API→等→残留才杀→复查拉起）
#   run-one.sh MAA|MaaEnd|OK-WW  # dispatch one script; refused while busy. A normal
#                                # daily-report row like any queue run.
#   run-one.sh MaaEnd --test     # my test run: turns debug mode on first (refused if it
#                                # cannot), then opens a test window; records inside it
#                                # are one summary line in the report, not rows
#   run-one.sh test-off          # close the window when done - or the user's own
#                                # manual runs get counted as tests too; turns debug
#                                # mode off again only if this window turned it on
#   run-one.sh test-status       # is a window open, and did it turn debug mode on
#                                # (healthcheck asks as well)
#   run-one.sh wait-idle [min]   # wait until no script and no game runs (default 120 min);
#                                # exit 0 idle, 1 still busy at the limit
#
# 为什么必须走这里：2026-09-01 上午,「派整条队列 + taskkill 队列成员」
# 让 AUTO-MAS 的整队重试和手动派发打架——MAA 重复吃药、三个游戏同时在线。
# 详见 scripts/windows/dispatch_guard.py 顶部注释。
set -euo pipefail
# Every call leaves one line in ~/.cache/ark-relay/mac_actions.log (lib/mac-action-log.sh).
# (`.` of a missing file ends a bash script, so it is looked for first: a copy of this script
# alone, as the tests make, still runs.)
ARK_ACTION_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/mac-action-log.sh"
if [ -f "$ARK_ACTION_LIB" ]; then
  # shellcheck source=lib/mac-action-log.sh
  . "$ARK_ACTION_LIB"; ark_action_log ${1+"$@"}
fi
HERE="$(cd "$(dirname "$0")" && pwd)"
G="$HERE/../windows/dispatch_guard.py"
case "${1:-status}" in
  status|stop|test-off|test-status) exec "$HERE/winrun.sh" --timeout 220 --py "$G" "${1}" ;;
  wait-idle)
    # Polls dispatch_guard.py idle (exit code, not the status wording). --timeout 220 is
    # the bound every call above uses; 30 s between polls - Measured: one status call over
    # winrun took 6-14 s (2026-10-24 11:05:56 and 11:06:14), so a poll never overlaps the next.
    # Optional --shutdown: once idle is proven, issue a guarded soft shutdown (winrun's
    # shutdown-guard re-checks busy atomically on Win11 before powering off).
    shift
    WAIT_MIN=120
    DO_SHUTDOWN=0
    for arg in "$@"; do
      case "$arg" in
        --shutdown) DO_SHUTDOWN=1 ;;
        ''|*[!0-9]*) echo "用法: $0 wait-idle [分钟] [--shutdown]" >&2; exit 2 ;;
        *) WAIT_MIN="$arg" ;;
      esac
    done
    end=$(( $(date +%s) + WAIT_MIN * 60 ))
    until "$HERE/winrun.sh" --timeout 220 --py "$G" idle >/dev/null 2>&1; do
      if [ "$(date +%s)" -ge "$end" ]; then
        echo "等了 ${WAIT_MIN} 分钟还在跑："
        "$HERE/winrun.sh" --timeout 220 --py "$G" status
        exit 1
      fi
      # Measured: a status call over winrun takes 6-14 s (2026-10-24 11:05:56 / 11:06:14).
      sleep 30
    done
    # Measured: as above, 6-14 s; 220 is the hang bound every call here uses.
    "$HERE/winrun.sh" --timeout 220 --py "$G" status
    if [ "$DO_SHUTDOWN" = 1 ]; then
      echo "已确认空闲，发起受守卫保护的软关机……"
      "$HERE/winrun.sh" 'shutdown /s /t 10'
    fi
    ;;
  *)
    "$HERE/winrun.sh" --timeout 220 --py "$G" start "$1" "${2:-}"
    echo "…75 秒后首查（先看报错）…"
    sleep 75
    "$HERE/winrun.sh" --timeout 220 --py "$G" status
    ;;
esac
