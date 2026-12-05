#!/usr/bin/env bash
# Where the relay put each run's evidence bundle, and how to open it.
#
#   scripts/mac/evidence.sh list        # runs → where each went (index mirrored from the machine when it is on)
#   scripts/mac/evidence.sh pull <run>  # fetch that run's files into ~/Claude/ark-evidence/<run>/ (COS or WeCom)
#   scripts/mac/evidence.sh open <run>  # gofile-era entries: open the download page in the browser
#   scripts/mac/evidence.sh daily <YYYY-MM-DD> [HH:MM HH:MM]
#                                       # fetch that day's relay.log + AUTO-MAS app.log from COS, slice to the window
#                                       # (machine can be off - the relay uploads one day object each day, fix bill L)
#
# The relay (ark_relay/features/evidence.py) sends bundles off the machine and writes
# `state/evidence/index.jsonl` there. Three stores, oldest last:
#   cos    - Tencent COS, signed GET with the COS_* values in ~/.config/ark/push.env
#   wecom  - WeCom file messages; the bytes are fetched back by media id within
#            WeCom's three days (WECOM_* in push.env), pieces p01of03 are joined
#   gofile - guest folder, web page only (its API refuses guest listing, 2026-09-12)
# This script keeps a local mirror of the index so the entries are known while
# the machine is off.
set -euo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
MAC_PY="${MAC_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$MAC_PY" ]; then
  echo "evidence: 找不到最新版 Homebrew Python（${MAC_PY}），拒绝回退系统旧版" >&2
  exit 1
fi
HERE="$(cd "$(dirname "$0")" && pwd)"
# 游戏机地址只从 lib/host_env.sh 取（唯一出处）；找不到就大声报错退出，不猜地址
ARK_HOST_ENV_LIB="$HERE/lib/host_env.sh"
if [ ! -f "$ARK_HOST_ENV_LIB" ]; then
  echo "evidence.sh: 找不到 ${ARK_HOST_ENV_LIB}（游戏机地址的唯一出处），不知道该连哪台机器" >&2
  exit 1
fi
# shellcheck source=lib/host_env.sh
. "$ARK_HOST_ENV_LIB"
GAME_HOST="$ARK_GAME_HOST"
MIRROR="$HOME/Claude/ark-evidence/index.jsonl"
mkdir -p "$(dirname "$MIRROR")"

refresh() {
  # Read-only: the relay's index is fetched, never written, so this is not
  # the "external script writes relay state" pattern the lint guards against.
  # shellcheck disable=SC1003  # Windows 路径里的反斜杠，不是想转义单引号
  idx='C:\ProgramData\ark-relay\'"state"'\evidence\index.jsonl'
  if ARK_HOST="$GAME_HOST" "$HERE/winrun.sh" --get "$idx" > "$MIRROR.tmp" 2>/dev/null \
     && [ -s "$MIRROR.tmp" ]; then
    mv "$MIRROR.tmp" "$MIRROR"
    echo "（索引刚从机器同步）"
  else
    rm -f "$MIRROR.tmp"
    echo "（机器不在线，用的是上次同步的索引）"
  fi
}

case "${1:-list}" in
  list)
    refresh
    "$MAC_PY" - "$MIRROR" <<'EOF'
import json, sys, pathlib
p = pathlib.Path(sys.argv[1])
if not p.exists():
    print("还没有任何索引"); sys.exit(0)
for ln in p.read_text(encoding="utf-8").splitlines():
    try:
        e = json.loads(ln)
    except ValueError:
        continue
    up = e.get("uploaded") or []
    err = e.get("errors") or []
    n = len(e.get('files') or [])
    # Since the one-file rule a run ships a single archive holding n files;
    # older rows uploaded the files themselves, so count what was actually sent.
    shipped = (f"1 个压缩包（内含 {n} 个文件）" if e.get("archive") and up
               else f"{len(up)}/{n} 个文件")
    print(f"{e.get('when','')[:16]}  {e.get('script'):6}  {e.get('run_id')}  {shipped}  {e.get('store','gofile')}  {e.get('page','')}"
          + ("  ⚠️ " + "；".join(err) if err else ""))
EOF
    ;;
  pull)
    run="${2:?usage: evidence.sh pull <run-id fragment>}"
    "$MAC_PY" "$HERE/lib/evidence_pull.py" "$MIRROR" "$run" "$HOME/Claude/ark-evidence" ;;
  open)
    run="${2:?usage: evidence.sh open <run-id fragment>}"
    page=$(grep -F "$run" "$MIRROR" | tail -1 | "$MAC_PY" -c 'import sys, json; print(json.loads(sys.stdin.read()).get("page", ""))')
    [ -n "$page" ] || { echo "索引里没有 $run 的下载页" >&2; exit 1; }
    echo "$page"; open "$page" ;;
  daily)
    shift
    "$MAC_PY" "$HERE/lib/evidence_pull.py" --daily "$@" ;;
  *) echo "usage: evidence.sh list | pull <run-id fragment> | open <run-id fragment> | daily <YYYY-MM-DD> [HH:MM HH:MM]" >&2; exit 2 ;;
esac
