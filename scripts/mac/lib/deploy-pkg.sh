# shellcheck shell=bash
# shellcheck disable=SC2034  # VER, CHANGED, SMOKE_*, WATCHDOG_FAIL_WHY are read by the caller
# Sourced by scripts/mac/deploy-relay.sh when the machine runs the installed relay
# (packaging/ark-relay.iss: task \ArkRelay\main, watchdog ArkRelayWatchdog). Replaces
# its steps 3-5.2 for that layout; the steps before (local gates, manifest) and after
# (COS, smoke, after-deploy check, manifest to GitHub) are the script's own.
#
# The installed relay runs {app}\versions\<current.txt>\ (relay/pkg_layout.py). So:
#   3p  push every file into a new folder {app}\versions\.incoming (one tar stream)
#   4p  scripts/windows/pkg_deploy.py commit: every hash checked there, then the folder
#       becomes versions\<n>, the recorded code version is n, current.txt -> n.
#       The folder in use is never written to.
#   (before 3p: nobody logged on at the console = exit 5, nothing changed; the relay
#   runs only in that session, so a start could not be judged.)
#   3.0p only when the machine's runtime - {app}\runtime\python, its Python and the
#       pinned packages - is not what packaging/build.py and relay/requirements.txt
#       build: build that runtime here (build.py --runtime-only), send it with a sha1
#       per file into {app}\runtime\.incoming, and have the machine check every file
#       and run it (pkg_deploy.py runtime-check). Not ready = exit 5, nothing changed.
#   4.5p the other installer-written files that changed (launch.py, switch.py,
#       legacy.py, handover\*; pkg_appfiles.py): pkg_deploy.py appfiles swaps them, the
#       old ones kept, before the restart, so the restart and the watch run through the
#       new launch.py. Not swapped = current.txt back, exit 8, the relay untouched.
#   4.6p only after 3.0p: pkg_deploy.py runtime, run on the new runtime's python.exe:
#       the new one copied to runtime\python.next, watchdog and relay stopped,
#       runtime\python -> python.prev and python.next -> python (two renames), probed,
#       the watchdog started on it. Failed = 5p's way back below.
#   5p  launch.py stop (waits until the relay has exited), schtasks /run \ArkRelay\main;
#       read current.txt and relay.log back
#   5.2 watch (deploy_watch.py --pkg)
#   5p not running, 5.2 not steady or 4.6p failed = the previous runtime back (4.6p
#   only), current.txt back to the previous folder, the files of 4.5p back, and restart
#   (exit 12; 13 when that does not hold either). The smoke gate in deploy-relay.sh takes
#   the same pkg_way_back; only after it passed does runtime-done drop .incoming
#   (python.prev stays until the next runtime change).
#   5.3 the watchdog service's file {app}\watchdog\ark_watchdog.py, outside the version
#       folders: only when its sha1 (info's WATCHDOG_SHA) differs from
#       packaging/watchdog/ark_watchdog.py - send it, pkg_deploy.py watchdog: copy,
#       install, restart, verify RUNNING. The relay is live by then; a failure sets
#       WATCHDOG_FAIL_WHY, and deploy-relay.sh still publishes COS, then exits 14.
# COS goes up only after the watch passed, as for the old relay (10-10).
#
# Uses from deploy-relay.sh: SSH_OPTS USER_AT HERE FILES WATCH_S.
# Sets for the steps after: VER LOGB64 CHANGED SMOKE_PY SMOKE_ARGS WATCHDOG_FAIL_WHY.

APP_WIN='C:\Program Files\ArkRelay'
PKGPY="\"$APP_WIN\\runtime\\python\\python.exe\""
PKG_DEPLOY='C:\Users\Administrator\ark-pkg-deploy.py'
WATCH_PY='C:\Users\Administrator\ark-deploy-watch.py'
WD_SRC="$HERE/../packaging/watchdog/ark_watchdog.py"
WD_STAGED='C:\Users\Administrator\ark-watchdog-new.py'
# Mac 侧用于打包运行环境与核对校验的最新版 Homebrew Python（自带 pip；绝不退回系统 3.9，不写死版本号）
RELAY_HOST_PY="${RELAY_HOST_PY:-/opt/homebrew/bin/python3}"
pkg_sha1() { "${RELAY_HOST_PY:-/opt/homebrew/bin/python3}" -c 'import hashlib,sys;print(hashlib.sha1(open(sys.argv[1],"rb").read()).hexdigest())' "$1"; }

# 第 2 层断电硬锁（08:22:00–08:46:59 CST 禁止安装版部署写盘与换运行时，返回 RC=78）
ARK_PC_LIB="$HERE/../scripts/mac/lib/powercut-guard.sh"
if [ -f "$ARK_PC_LIB" ]; then
  # shellcheck source=scripts/mac/lib/powercut-guard.sh
  . "$ARK_PC_LIB"
  ark_powercut_guard 2 "deploy-pkg.sh" || exit $?
fi

pkg_ssh() { ssh "${SSH_OPTS[@]}" "$USER_AT" "$@" 2>&1 | LC_ALL=C tr -d '\r'; }
# 大文件 tar 流独立走非复用单连接：不拖死全局 ControlMaster，放宽 ServerAlive 防晚高峰跨境抖动断流，且关 SSH 重复压缩
BULK_SSH_OPTS=(-o ControlMaster=no -o ControlPath=none -o ServerAliveInterval=30 -o ServerAliveCountMax=6 -o Compression=no)
# Commands whose program path has a space go through base64 pwsh (repo rule 3): cmd.exe
# keeps a quoted program path only when the line holds exactly two quotes (cmd /? on /C),
# and these need a quoted argument as well. pkg_py <args...> runs the package's Python
# with them, each argument single-quoted for PowerShell. pkg_py_at <python.exe> <args...>
# runs another Python on the machine (the new runtime's, for the swap) the same way.
pkg_py() { pkg_py_at "$APP_WIN\runtime\python\python.exe" "$@"; }
pkg_py_at() {
  local a ps="[Console]::OutputEncoding = [Text.Encoding]::UTF8; & '$1' -X utf8"
  shift
  for a in "$@"; do ps+=" '${a//\'/\'\'}'"; done
  ps+="; exit \$LASTEXITCODE"
  pkg_ssh "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -EncodedCommand $(printf '%s' "$ps" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')"
}

echo "▶ 3/5 推进新的版本文件夹（安装版：$APP_WIN\\versions）"
if ! scp -q "${SSH_OPTS[@]}" "$HERE/../scripts/windows/pkg_deploy.py" "${USER_AT}:C:/Users/Administrator/ark-pkg-deploy.py" \
   || ! scp -q "${SSH_OPTS[@]}" "$HERE/../scripts/windows/deploy_watch.py" "${USER_AT}:C:/Users/Administrator/ark-deploy-watch.py"; then
  echo "  ✋ 部署用的两个脚本没送上机器，什么都没改" >&2
  exit 5
fi
# One EXIT trap for the whole deploy (it replaces deploy-relay.sh's, which only removed GATED):
# also the watch output below and deploy-relay.sh's DEPLOYED_NOTES, set later and read at exit.
trap 'rm -rf "$GATED" "${WATCH_OUT:-}" "${DEPLOYED_NOTES:-}"; ssh "${SSH_OPTS[@]}" "$USER_AT" "del $PKG_DEPLOY & del $WATCH_PY & del $WD_STAGED" >/dev/null 2>&1 || true' EXIT
# The plain installer-written files: info returns each one's sha1 on the machine, and
# step 4.5p swaps only the ones that differ from the repo.
APPFILES_LIST=$("${RELAY_HOST_PY:-/opt/homebrew/bin/python3}" "$HERE/../scripts/mac/lib/pkg_appfiles.py" list)
# shellcheck disable=SC2046  # one argument per path on purpose (no spaces in them)
INFO=$(pkg_py "$PKG_DEPLOY" info "$APP_WIN" $(cut -f1 <<<"$APPFILES_LIST") || true)
PREV=$(sed -n 's/^CUR=//p' <<<"$INFO")
WD_SHA=$(sed -n 's/^WATCHDOG_SHA=//p' <<<"$INFO")
if [ -z "$PREV" ]; then
  echo "  ✋ 读不到机器上正在用的版本（current.txt），什么都没改：" >&2
  printf '%s\n' "$INFO" | tail -5 | sed 's/^/      /' >&2
  exit 5
fi
echo "    正在用的版本文件夹：$PREV"
# The relay runs only in the console user's session: with nobody logged on, a new
# version cannot start, and a failed start would say nothing about the new code.
CONSOLE=$(sed -n 's/^CONSOLE=//p' <<<"$INFO")
if [ -z "$CONSOLE" ]; then
  echo "  ✋ 游戏机上没人登录桌面，中继起不来，没法确认新版本能跑，什么都没改（正在用的还是 ${PREV}）" >&2
  exit 5
fi
printf '%s\n' "$INFO" >"$GATED/pkg-info.txt"

# >>> runtime prepare
# 3.0p: the runtime the repo builds, made here, sent, checked and run on the machine;
# nothing there is changed yet. Sets RUNTIME_WANT (Python version, then the pins, as
# pkg_deploy.py takes them) and RUNTIME_PY_EXE (the new runtime's python.exe there);
# 1 = not ready (RUNTIME_WHY).
RUNTIME_WANT=()
RUNTIME_PY_EXE=""
RUNTIME_WHY=""
pkg_runtime_prepare() {
  local want dir inc out mac_py="${MAC_PY:-/opt/homebrew/bin/python3}" py_host="${RELAY_HOST_PY:-/opt/homebrew/bin/python3}"
  if ! want=$("$mac_py" "$HERE/../scripts/mac/lib/pkg_appfiles.py" runtime-want); then
    RUNTIME_WHY="relay/requirements.txt 里有不是精确版本号的行"
    return 1
  fi
  # shellcheck disable=SC2206  # one word per line on purpose (versions, name==version)
  RUNTIME_WANT=($want)
  if [ ! -x "$py_host" ]; then
    RUNTIME_WHY="Mac 上找不到用于打包运行环境的最新版 Python（${py_host}），打不了运行环境"
    return 1
  fi
  dir=$(mktemp -d)
  if ! "$py_host" "$HERE/../packaging/build.py" --runtime-only "$dir/rt" >"$dir/build.log" 2>&1; then
    RUNTIME_WHY="在 Mac 上打运行环境失败：$(tail -1 "$dir/build.log")"
  else
    "$mac_py" "$HERE/../scripts/mac/lib/pkg_appfiles.py" runtime-list "$dir/rt/runtime/python" >"$dir/rt/runtime/files.sha1"
    echo "    打好了：$(wc -l <"$dir/rt/runtime/files.sha1" | tr -d ' ') 个文件，$(du -sh "$dir/rt/runtime/python" | cut -f1)"
    inc=$(pkg_py "$PKG_DEPLOY" runtime-stage "$APP_WIN" | sed -n 's/^RUNTIME_IN=//p' || true)
    if [ -z "$inc" ]; then
      RUNTIME_WHY="机器上放新运行环境的文件夹没建起来"
    elif ! COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - -C "$dir/rt/runtime" python files.sha1 \
         | ssh "${SSH_OPTS[@]}" -o ControlMaster=no -o ControlPath=none -o ServerAliveInterval=30 -o ServerAliveCountMax=6 -o Compression=no "$USER_AT" "tar xzf - -C \"$inc\""; then
      RUNTIME_WHY="新运行环境没推上机器"
    else
      out=$(pkg_py "$PKG_DEPLOY" runtime-check "$APP_WIN" "${RUNTIME_WANT[@]}" || true)
      RUNTIME_PY_EXE=$(sed -n 's/^RUNTIME_READY=//p' <<<"$out")
      if [ -z "$RUNTIME_PY_EXE" ]; then
        RUNTIME_WHY=$(sed -n 's/^RUNTIME_FAIL //p' <<<"$out" | tail -1)
        [ -n "$RUNTIME_WHY" ] || RUNTIME_WHY="机器上没给结果：$(tail -1 <<<"$out")"
      else
        echo "    机器上核过 $(sed -n 's/^RUNTIME_FILES //p' <<<"$out") 个文件的哈希，新的 python.exe 试跑过：Python ${RUNTIME_WANT[0]}，${RUNTIME_WANT[*]:1}"
      fi
    fi
  fi
  rm -rf "$dir"
  [ -z "$RUNTIME_WHY" ]
}
# <<< runtime prepare
RUNTIME_SWAP=0
if ! RUNTIME_GAP=$("${RELAY_HOST_PY:-/opt/homebrew/bin/python3}" "$HERE/../scripts/mac/lib/pkg_appfiles.py" runtime-gap "$GATED/pkg-info.txt"); then
  echo "▶ 3.0/5 机器上的运行环境（Python 和它装的包）跟仓库要的不一样，打一份新的送上去先试跑（还没换）："
  printf '%s\n' "$RUNTIME_GAP" | sed 's/^/      /'
  if ! pkg_runtime_prepare; then
    echo "  ✋ 新运行环境没准备好（${RUNTIME_WHY}），什么都没改（正在用的还是 ${PREV}）" >&2
    exit 5
  fi
  RUNTIME_SWAP=1
fi
APP_CHANGED=$("${RELAY_HOST_PY:-/opt/homebrew/bin/python3}" "$HERE/../scripts/mac/lib/pkg_appfiles.py" changed "$GATED/pkg-info.txt")
INC=$(pkg_py "$PKG_DEPLOY" stage "$APP_WIN" | sed -n 's/^INCOMING=//p' || true)
if [ -z "$INC" ]; then
  echo "  ✋ 新版本文件夹没建起来，什么都没改" >&2
  exit 5
fi
# 增量复用：先传 manifest.json，由游戏机把 current 版本里 sha1+sha256 均未变的文件直接本地拷入 .incoming，
# Mac 只回传改动/新增文件；若增量步骤异常则自动回退全量 tar 推送。step 4 仍会逐文件双哈希验全量。
SEEDED_INFO=""
NEED_FILES=""
if COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - manifest.json \
     | ssh "${SSH_OPTS[@]}" "$USER_AT" "tar xzf - -C \"$INC\""; then
  SEED_OUT=$(pkg_py "$PKG_DEPLOY" seed "$APP_WIN" || true)
  SEEDED_INFO=$(sed -n 's/^SEEDED //p' <<<"$SEED_OUT" | tail -1)
  NEED_FILES=$(sed -n 's/^NEED //p' <<<"$SEED_OUT")
fi
if [ -n "$SEEDED_INFO" ]; then
  if [ -n "$NEED_FILES" ]; then
    # shellcheck disable=SC2086  # NEED_FILES is a word list of changed relative paths
    if ! COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - $NEED_FILES \
         | ssh "${SSH_OPTS[@]}" "${BULK_SSH_OPTS[@]}" "$USER_AT" "tar xzf - -C \"$INC\""; then
      echo "  ✋ 增量推送失败，什么都没切换（正在用的还是 ${PREV}）" >&2
      exit 5
    fi
    echo "    已复用上一版 ${SEEDED_INFO} 个未变文件，增量推送 $(wc -w <<<"$NEED_FILES" | tr -d ' ') 个改动文件到 ${INC}"
  else
    echo "    已复用上一版 ${SEEDED_INFO} 个未变文件（0 个文件改动），写入 ${INC}"
  fi
else
  # All files, not only the changed ones: the new folder starts empty. One tar stream
  # (2026-09-08: 71 files in 2 s, against 119 s one scp each); no ._ files (see step 3 above).
  # shellcheck disable=SC2086  # FILES is a word list on purpose
  if ! COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - manifest.json $FILES \
       | ssh "${SSH_OPTS[@]}" "${BULK_SSH_OPTS[@]}" "$USER_AT" "tar xzf - -C \"$INC\""; then
    echo "  ✋ 推送失败，什么都没切换（正在用的还是 ${PREV}）" >&2
    exit 5
  fi
  echo "    推了 $(($(wc -w <<<"$FILES") + 1)) 个文件到 ${INC}"
fi

lap
echo "▶ 4/5 逐文件核对哈希，核对过了才切到新文件夹"
COMMIT=$(pkg_py "$PKG_DEPLOY" commit "$APP_WIN" || true)
if ! grep -q '^NAME=' <<<"$COMMIT"; then
  echo "  ✋ 没切到新版本（正在用的还是 ${PREV}）：" >&2
  printf '%s\n' "$COMMIT" | tail -5 | sed 's/^/      /' >&2
  exit 8
fi
NEW=$(sed -n 's/^NAME=//p' <<<"$COMMIT")
VER=$("${RELAY_HOST_PY:-/opt/homebrew/bin/python3}" -c "import json;print(json.load(open('manifest.json'))['version'])")
grep '^HASH-OK' <<<"$COMMIT" | sed 's/^/    /'
echo "    current.txt：$PREV → ${NEW}（code-version = ${VER}）"

# >>> appfiles step
# The installer-written files outside the version folders that changed (APP_CHANGED,
# from info's sha1s): sent in one tar stream laid out as under {app}, then
# pkg_deploy.py appfiles checks every hash and that each file loads, and only then
# swaps them, keeping the old ones for appfiles-back. 1 = not swapped (APPFILES_WHY);
# the caller runs appfiles-back in case the answer was lost half way.
APPFILES_WHY=""
pkg_appfiles_step() {
  local dir rel src inc out pairs=() rels=()
  dir=$(mktemp -d)
  while IFS=$'\t' read -r rel src; do
    grep -qxF "$rel" <<<"$APP_CHANGED" || continue
    mkdir -p "$dir/$(dirname "$rel")"
    cp "$HERE/../$src" "$dir/$rel"
    rels+=("$rel")
    pairs+=("$rel=$(pkg_sha1 "$dir/$rel")")
  done <<<"$APPFILES_LIST"
  inc=$(pkg_py "$PKG_DEPLOY" appfiles-stage "$APP_WIN" | sed -n 's/^APPFILES_IN=//p' || true)
  if [ -z "$inc" ]; then
    APPFILES_WHY="机器上放文件的临时文件夹没建起来"
  elif ! COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - -C "$dir" "${rels[@]}" \
       | ssh "${SSH_OPTS[@]}" "$USER_AT" "tar xzf - -C \"$inc\""; then
    APPFILES_WHY="文件没推上机器"
  else
    out=$(pkg_py "$PKG_DEPLOY" appfiles "$APP_WIN" "${pairs[@]}" || true)
    grep -E '^APPFILE' <<<"$out" | sed 's/^/    /' || true
    if ! grep -q '^APPFILES_OK' <<<"$out"; then
      APPFILES_WHY=$(sed -n 's/^APPFILES_FAIL //p' <<<"$out" | tail -1)
      [ -n "$APPFILES_WHY" ] || APPFILES_WHY="机器上没给结果：$(tail -1 <<<"$out")"
    fi
  fi
  rm -rf "$dir"
  [ -z "$APPFILES_WHY" ]
}
# <<< appfiles step
APPFILES_SWAPPED=0
if [ -n "$APP_CHANGED" ]; then
  echo "▶ 4.5/5 安装目录里这几个文件改了，重启前换上：$(tr '\n' ' ' <<<"$APP_CHANGED")"
  if ! pkg_appfiles_step; then
    echo "  ✋ 没换成（${APPFILES_WHY}），中继没动过；先把换了一半的放回去、current.txt 退回 ${PREV}：" >&2
    # 两步回退都按真实结果报：放回去要退出码 0，退回要读回 CURRENT=<上一版>，做不成就大声说并按「机器是坏的」退出
    BACK45_BAD=""
    if ! BACK45=$(pkg_py "$PKG_DEPLOY" appfiles-back "$APP_WIN"); then
      BACK45_BAD+="安装目录里换了一半的文件没放回去；"
    fi
    printf '%s\n' "$BACK45" | tail -1 | sed 's/^/      /' >&2
    if ! BACK45=$(pkg_py "$PKG_DEPLOY" back "$APP_WIN" "$PREV") || ! grep -qx "CURRENT=${PREV}" <<<"$BACK45"; then
      BACK45_BAD+="current.txt 没退回 ${PREV}；"
    fi
    printf '%s\n' "$BACK45" | tail -1 | sed 's/^/      /' >&2
    if [ -n "$BACK45_BAD" ]; then
      echo "  ❌❌❌ 回退没做成：${BACK45_BAD}机器上现在新旧混着，中继下次启动可能起不来——必须立刻有人处理。" >&2
      exit 13
    fi
    echo "  ↩️ 已放回、current.txt 已退回 ${PREV}，中继没动过。这次部署失败。" >&2
    exit 8
  fi
  APPFILES_SWAPPED=1
else
  echo "    安装目录里的 launch.py / switch.py / legacy.py / handover 都没变，不动它们"
fi

# >>> runtime swap
# 4.6p: the runtime of 3.0p swapped in, on its own python.exe (the old one's DLLs are
# held by the relay and the watchdog, which the swap stops). Then the same check as the
# gate, against what now runs. 1 = not swapped or not verified (RUNTIME_WHY); the
# machine side has already put the previous runtime back when it reported a failure,
# and the way back below runs runtime-back anyway (a lost answer, a failed check).
RUNTIME_TOUCHED=0
pkg_runtime_swap() {
  local out gap
  RUNTIME_TOUCHED=1
  out=$(pkg_py_at "$RUNTIME_PY_EXE" "$PKG_DEPLOY" runtime "$APP_WIN" "${RUNTIME_WANT[@]}" || true)
  grep -E '^RUNTIME' <<<"$out" | sed 's/^/    /' || true
  if ! grep -q '^RUNTIME=swapped' <<<"$out"; then
    RUNTIME_WHY=$(sed -n 's/^RUNTIME_FAIL //p' <<<"$out" | tail -1)
    [ -n "$RUNTIME_WHY" ] || RUNTIME_WHY="机器上没给结果：$(tail -1 <<<"$out")"
    return 1
  fi
  pkg_py "$PKG_DEPLOY" info "$APP_WIN" >"$GATED/pkg-info-runtime.txt" || true
  if ! gap=$("${RELAY_HOST_PY:-/opt/homebrew/bin/python3}" "$HERE/../scripts/mac/lib/pkg_appfiles.py" runtime-gap "$GATED/pkg-info-runtime.txt"); then
    RUNTIME_WHY="换完再核对不上：$(head -1 <<<"$gap")"
    return 1
  fi
  echo "    换完核对：机器上的运行环境就是仓库要的（Python ${RUNTIME_WANT[0]}，${RUNTIME_WANT[*]:1}）"
}
# <<< runtime swap
FAILED_WHY=""
if [ "$RUNTIME_SWAP" = 1 ]; then
  echo "▶ 4.6/5 换运行环境：停看门服务和中继，旧的改名留底（runtime\\python.prev），放新的，核版本，看门服务在新的上起来"
  pkg_runtime_swap || FAILED_WHY="运行环境没换成（${RUNTIME_WHY}）"
fi

# Stop (launch.py stop waits until the relay has exited), then the logon task. If the
# watchdog starts it first, the task run is ignored (IgnoreNew) - either way it runs
# the folder current.txt now names.
# "Running" counts only a relay process that was not there before the stop: when
# launch.py stop did not get the old one out, it is still matched by its command line, and
# until 12-05 that read as the new version up (Gemini B P0-3). An old one still alive is
# STATE=OldStillRunning, so the deploy fails and takes the way back.
read -r -d '' PKG_RESTART_PS1 <<'PS1' || true
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'
$app = 'C:\Program Files\ArkRelay'
$py = "$app\runtime\python\python.exe"
# T0 before the stop: the watchdog may start the new folder while launch.py stop is still waiting
# (10-11 17:50:49 the new folder logged its start before T0 was read, so the watch missed it and rolled back).
Write-Output ("T0=" + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'))
function Get-Relay {
  @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -EA SilentlyContinue |
    Where-Object { $_.CommandLine -like '*ArkRelay\launch.py*' -and $_.CommandLine -notlike '*relaunch*' })
}
$old = @(Get-Relay | ForEach-Object { $_.ProcessId })
& $py "$app\launch.py" stop | Out-Null
Write-Output ("STOPPED_OK=" + ($LASTEXITCODE -eq 0))
$left = @(Get-Relay | Where-Object { $old -contains $_.ProcessId })
& schtasks.exe /run /tn '\ArkRelay\main' | Out-Null
Write-Output ("RUN_RC=" + $LASTEXITCODE)
$deadline = (Get-Date).AddSeconds(40)
$up = $false
while (-not $left.Count -and (Get-Date) -lt $deadline) {
  Start-Sleep -Seconds 2
  if (@(Get-Relay | Where-Object { $old -notcontains $_.ProcessId }).Count) { $up = $true; break }
}
Write-Output ("STATE=" + $(if ($left.Count) { 'OldStillRunning' } elseif ($up) { 'Running' } else { 'Stopped' }))
Write-Output ("CURRENT=" + (Get-Content "$app\current.txt" -Raw).Trim())
Start-Sleep -Seconds 3
try {
  $tail = Get-Content 'C:\ProgramData\ark-relay\relay.log' -Tail 6 -Encoding utf8
  Write-Output ("LOG=" + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($tail -join "`n"))))
} catch {}
PS1
PKG_ENC=$(printf '%s' "$PKG_RESTART_PS1" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')
pkg_restart() {
  OUT=$(pkg_ssh "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -EncodedCommand $PKG_ENC" || true)
  STATE=$(LC_ALL=C sed -n 's/^STATE=//p' <<<"$OUT")
  [ "$STATE" = OldStillRunning ] && echo "    ❌ 旧中继没停下（launch.py stop 之后还在跑），不能当新版本起来了" >&2
  LC_ALL=C grep -q '^RUN_RC=0$' <<<"$OUT" || echo "    ⚠️ schtasks /run \\ArkRelay\\main 退出码 $(LC_ALL=C sed -n 's/^RUN_RC=//p' <<<"$OUT")（看门服务先拉起时也会这样，以上面的进程判断为准）" >&2
  T0=$(LC_ALL=C sed -n 's/^T0=//p' <<<"$OUT")
  CURRENT=$(LC_ALL=C sed -n 's/^CURRENT=//p' <<<"$OUT")
}

lap
WATCH_OUT=$(mktemp)
# 4.6p failed: no restart here, straight to the way back.
if [ -z "$FAILED_WHY" ]; then
  echo "▶ 5/5 重启中继并确认真的起来了"
  pkg_restart
  grep -q 'STOPPED_OK=True' <<<"$OUT" \
    && echo "    停止确认：旧的已退出" \
    || echo "    停止确认：没等到旧的退出（继续启动了）"
  if [ -z "$STATE" ]; then
    echo "    restart script output (no STATE line):"; printf '%s\n' "$OUT" | head -20 | sed 's/^/      /'
  fi
  if [ "$STATE" != "Running" ] || [ "$CURRENT" != "$NEW" ]; then
    FAILED_WHY="新版本没起来（中继：${STATE:-未知}，current.txt：${CURRENT:-读不到}，应为 ${NEW}）"
  else
    echo "    启动确认：在跑，用的是 $CURRENT"
    if LOGB64=$(sed -n 's/^LOG=//p' <<<"$OUT") && [ -n "$LOGB64" ]; then
      printf '%s' "$LOGB64" | base64 -d 2>/dev/null | sed 's/^/    /' || true
    fi
    echo "▶ 5.2/5 上线后盯到稳（不重启满 24 秒即过，最多 ${WATCH_S} 秒，开机预更新在跑就再等它跑完；不许重启、开机自检要全过、要挂上调度程序句柄）"
    # --root: the started version's own pre-update budgets (deploy_watch.preupdate_cap_s).
    pkg_py "$WATCH_PY" watch 'C:\ProgramData\ark-relay\relay.log' "$T0" "$WATCH_S" deploy --pkg \
      --root "$APP_WIN\\versions\\$NEW" | tee "$WATCH_OUT" | sed 's/^/    /' || true
    grep -q '^WATCH_OK' "$WATCH_OUT" \
      || FAILED_WHY="上线后没稳住：$(sed -n 's/^WATCH_FAIL //p' "$WATCH_OUT" | tail -1)"
  fi
fi
# 唯一一份回退：运行环境（这次换过才换回）、current.txt 退回上一版、安装目录文件放回、
# 重启、盯 60 秒。上线没稳住（下面）和冒烟/补丁没贴上（deploy-relay.sh）都走这一份；
# 运行环境的 runtime-done 放到冒烟之后，回退时 runtime-back 依靠的新运行环境还在。
# 返回 0＝退回后稳住。
pkg_way_back() {
  local bad=""
  if [ "$RUNTIME_TOUCHED" = 1 ]; then
    echo "▶ 运行环境换回原来的（runtime\\python.prev）"
    pkg_py_at "$RUNTIME_PY_EXE" "$PKG_DEPLOY" runtime-back "$APP_WIN" | tail -1 | sed 's/^/    /' \
      || { bad+="运行环境没换回 runtime\\python.prev；"; echo "    ❌ 运行环境没换回去（runtime-back 失败）" >&2; }
  fi
  echo "▶ 自动退回上一版 ${PREV}（current.txt 改回去，新文件夹留着查）"
  BACK=$(pkg_py "$PKG_DEPLOY" back "$APP_WIN" "$PREV") || bad+="back 命令失败；"
  printf '%s\n' "$BACK" | tail -2 | sed 's/^/    /'
  if [ "$APPFILES_SWAPPED" = 1 ]; then
    pkg_py "$PKG_DEPLOY" appfiles-back "$APP_WIN" | tail -1 | sed 's/^/    /' \
      || { bad+="安装目录文件没放回去；"; echo "    ❌ 安装目录文件没放回去（appfiles-back 失败）" >&2; }
  fi
  pkg_restart
  echo "    退回后：中继 ${STATE:-未知}，current.txt $CURRENT"
  pkg_py "$WATCH_PY" watch 'C:\ProgramData\ark-relay\relay.log' "$T0" 60 rollback "$PREV" --pkg \
    | tee "$WATCH_OUT" | sed 's/^/    /' || true
  [ -z "$bad" ] || echo "❌❌❌ 回退有几步没做成：${bad}" >&2
  [ -z "$bad" ] && [ "$CURRENT" = "$PREV" ] && [ "$STATE" = "Running" ] && grep -q '^WATCH_OK' "$WATCH_OUT"
}
if [ -n "$FAILED_WHY" ]; then
  echo "❌❌ $FAILED_WHY"
  if pkg_way_back; then
    echo "↩️  已自动退回上一版 ${PREV}，退回后 60 秒没有重启。这次部署失败，没有发到 COS。"
    exit 12
  fi
  echo "❌❌❌ 退回上一版后也没稳住——中继现在可能是坏的，必须立刻有人处理。"
  exit 13
fi

# >>> watchdog step
# The watchdog service runs {app}\watchdog\ark_watchdog.py, outside the version folders,
# which until 10-11 only the installer wrote: a watchdog fix (d0c0e12b) needed setup.exe
# run again. Now a deploy brings it too, after the relay is live and watched, so a
# failure here never holds back the relay's own update. $1 is the installed file's sha1
# (info's WATCHDOG_SHA). An unchanged file sends nothing and runs nothing. A failure
# sets WATCHDOG_FAIL_WHY (deploy-relay.sh reports it and exits 14 after COS); the
# machine side has put the previous file back and started the service on it.
WATCHDOG_FAIL_WHY=""
pkg_watchdog_step() {
  local want out why
  want=$(pkg_sha1 "$WD_SRC")
  if [ "$1" = "$want" ]; then
    echo "    看门服务的文件没变（${want:0:8}），不动它"
    return 0
  fi
  echo "▶ 5.3/5 看门服务的文件改了（${1:0:8} → ${want:0:8}），换上新的并重启看门服务"
  if ! scp -q "${SSH_OPTS[@]}" "$WD_SRC" "${USER_AT}:C:/Users/Administrator/ark-watchdog-new.py"; then
    WATCHDOG_FAIL_WHY="看门服务的新文件没送上机器，机器上跑的还是旧的"
    return 0
  fi
  out=$(pkg_py "$PKG_DEPLOY" watchdog "$APP_WIN" "$want" "$WD_STAGED" || true)
  printf '%s\n' "$out" | grep -E '^(WATCHDOG|install:)' | sed 's/^/    /' || true
  if ! grep -q '^WATCHDOG=' <<<"$out"; then
    why=$(sed -n 's/^WATCHDOG_FAIL //p' <<<"$out" | tail -1)
    [ -n "$why" ] || why="机器上没给结果：$(tail -1 <<<"$out")"
    WATCHDOG_FAIL_WHY="看门服务没换成新的（${why}）$(sed -n 's/^WATCHDOG_RESTORED /；/p' <<<"$out" | tail -1)"
  fi
}
# <<< watchdog step
pkg_watchdog_step "$WD_SHA"

# For the steps after: the smoke imports the whole new folder with the package's Python
# (every file is new to that folder). This line holds exactly the two quotes around the
# program path (see pkg_py).
CHANGED=""
SMOKE_PY="$PKGPY"
SMOKE_ARGS="--pkg-version=$NEW"
