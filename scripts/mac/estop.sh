#!/usr/bin/env bash
# 红按钮 —— 一键停掉游戏机上的一切：AUTO-MAS、全部脚本、全部游戏。
#
#   scripts/mac/estop.sh            # 停：杀进程 + 关队列定时（默认，最彻底）
#   scripts/mac/estop.sh --list     # 只看现在有什么在跑，不动手
#   scripts/mac/estop.sh --keep-queue   # 只杀进程，不碰队列定时
#   scripts/mac/estop.sh --restore  # 把队列定时改回 True（停完之后恢复用）
#
# 为什么这个脚本长这样，全是 2026-08-26 那次事故当场踩出来的：
#
#   * **用 base64 编码的 pwsh**。那天 `pwsh -c "...match \"A|B\"..."` 被 bash/ssh/cmd
#     三层引号吃掉，报 `'Wuthering' 不是内部或外部命令`。EncodedCommand 没有引号问题。
#   * **用 pwsh 7 不用 powershell 5.1**。5.1 读 UTF-8 的 JSON 会乱码，
#     `ConvertFrom-Json` 直接失败。见 memory `use-pwsh7-not-powershell51`。
#   * **先杀进程再动 API**。那天 MAS 的配置接口回 `配置已锁定, 无法修改`，
#     连试 18 次都写不进去；而进程是一定杀得掉的。API 只当补充。
#   * **杀完必须回查**。那天杀完 Endfield，它立刻被 AUTO-MAS 用新 PID 拉起来了。
#     不回查就会以为停干净了。所以这里杀两轮 + 最终确认。
#   * **AUTO-MAS 必须一起杀**。只杀游戏没用，编排器还在就会重新拉起来。
#
# **It stops the relay too**: the relay brings AUTO-MAS back (evidence at step ⓪), so
# without that this red button does nothing. The cost is no notifications while it is
# stopped, so --restore has to follow. Only the installed relay exists (packaging/: task
# \ArkRelay\main + watchdog service ArkRelayWatchdog); the old Windows service ark-relay
# was deleted on 2026-10-11 (scripts/windows/retire_legacy.py) and nothing here touches it.
set -uo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
MAC_PY="${MAC_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$MAC_PY" ]; then
  echo "estop: 找不到最新版 Homebrew Python（${MAC_PY}），拒绝回退系统旧版" >&2
  exit 1
fi
# Every call leaves one line in ~/.cache/ark-relay/mac_actions.log (lib/mac-action-log.sh).
# (`.` of a missing file ends a bash script, so it is looked for first: a copy of this script
# alone, as the tests make, still runs.)
ARK_ACTION_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/mac-action-log.sh"
if [ -f "$ARK_ACTION_LIB" ]; then
  # shellcheck source=lib/mac-action-log.sh
  . "$ARK_ACTION_LIB"; ark_action_log ${1+"$@"}
fi

# 游戏机地址和 AUTO-MAS 端口只从 lib/host_env.sh 取（唯一出处）；找不到就大声报错退出，不猜地址
ARK_HOST_ENV_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/host_env.sh"
if [ ! -f "$ARK_HOST_ENV_LIB" ]; then
  echo "estop: 找不到 ${ARK_HOST_ENV_LIB}（游戏机地址的唯一出处），不知道该停哪台机器" >&2
  exit 1
fi
# shellcheck source=lib/host_env.sh
. "$ARK_HOST_ENV_LIB"
HOST="$ARK_GAME_HOST"
USER_AT="Administrator@${HOST}"
API="http://${HOST}:${ARK_GAME_MAS_PORT}"
SSH=(ssh -o ConnectTimeout=25 -o ServerAliveInterval=5 -o ServerAliveCountMax=3)

# ── 关停顺序：MAS → 脚本 → 游戏。顺序错了等于没关。 ───────────
#
# 2026-08-26 事故当天我先杀 MAA/MaaEnd/Endfield，**没杀 AUTO-MAS**，
# 编排器还活着，Endfield 立刻用新 PID 回来了。用户原话：
# 「你一个都没有关成功，全是我手动关的，因为 mas 一直在拉进程，
#   你没有先关 mas，后关脚本，然后关游戏」。
#
# 所以这里**分三层、按顺序杀，每层杀完确认死透了再进下一层**。
# 不要合并成一条正则一次性 Stop-Process —— 那样 Get-Process 的返回顺序
# 决定了谁先死，AUTO-MAS 可能排在最后，坑一模一样。
TIER1_MAS='AUTO-MAS'                                   # 编排器：必须第一个死
TIER2_SCRIPT='MaaEnd|^MAA$|ok-ww|okww|ok_ww'           # 脚本
TIER3_GAME='Endfield|Client-Win64|Wuthering|wuwa|KRSDK|KRLauncher|dnplayer|LdVBoxHeadless'
PATTERN="$TIER1_MAS|$TIER2_SCRIPT|$TIER3_GAME"

# OK-WW does not run under a process called ok-ww. `ok-ww.exe` is only the pyappify
# launcher and does not exist at all on an automated run: what runs is
# data\apps\ok-ww\python\pythonw.exe ...\working\main.py. A ProcessName match
# cannot see a command line, so tier 2 matched **zero** processes - and the final
# check used the same list, so it printed 「✅ 进程干净了」 while the game was still
# playing itself. dispatch_guard.py already solved this with Win32_Process +
# CommandLine; this catches up. Get-Targets = matched by name, plus any python
# whose command line mentions ok-ww.
PS_TARGETS=$(cat <<'PSFN'
function Get-Targets($re) {
  $byName = @(Get-Process | Where-Object { $_.ProcessName -match $re })
  $extra = @()
  if ($re -match "ok.?ww") {
    $ids = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' or Name='python.exe'" |
             Where-Object { $_.CommandLine -like "*\ok-ww\*" } |
             Select-Object -ExpandProperty ProcessId)
    foreach ($i in $ids) {
      if ($byName.Id -notcontains $i) {
        $pp = Get-Process -Id $i -ErrorAction SilentlyContinue
        if ($pp) { $extra += $pp }
      }
    }
  }
  return @($byName + $extra)
}
PSFN
)

MODE="stop"
KEEP_QUEUE=0
for a in "$@"; do
  case "$a" in
    --list)       MODE="list" ;;
    --restore)    MODE="restore" ;;
    --keep-queue) KEEP_QUEUE=1 ;;
    -h|--help)    sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "不认识的参数: $a" >&2; exit 2 ;;
  esac
done

# 第 1 层断电硬锁（08:40:00–08:45:59 CST 禁止向游戏机发远程命令，返回 RC=78）
ARK_PC_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/powercut-guard.sh"
if [ -f "$ARK_PC_LIB" ]; then
  # shellcheck source=lib/powercut-guard.sh
  . "$ARK_PC_LIB"
  ark_powercut_guard 1 "estop.sh" || exit $?
fi

# 把一段 PowerShell 编码后送过去执行（显式走 PowerShell 7 完整路径，禁裸 pwsh 与 5.1）。
PWSH_WIN='C:\Program Files\PowerShell\7\pwsh.exe'
run_ps() {
  local b64
  b64=$(printf '%s' "$1" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')
  "${SSH[@]}" "$USER_AT" "\"${PWSH_WIN}\" -NoProfile -EncodedCommand $b64" 2>&1
}

# ── Which relay this machine runs ─────────────────────────────
# Installed relay (packaging/switch.py install): the logon task \ArkRelay\main runs
# {app}\runtime\python\pythonw.exe "{app}\launch.py"; the watchdog service
# ArkRelayWatchdog runs that task again within 30 s whenever the relay is gone
# (packaging/watchdog/ark_watchdog.py CHECK_S), so it has to be stopped first.
# The relay holds the mutex Global\ArkRelayMain for as long as it runs (relay/app_main.py
# MUTEX), which is how "running" is told - the same test as the phone page
# (relay/ark_relay/features/snapshot.py _relay_state). The install folder is read
# off the task, not assumed: the installer lets it be chosen.
# relay_layout says `pkg` when the task or the watchdog is registered (enabled or not:
# estop itself disables both) and `missing` when neither is. An empty answer (ssh timed
# out, pwsh failed) is neither: the callers then stop / start the installed relay anyway.
PS_PKG=$(cat <<'PSFN'
$ErrorActionPreference = 'Continue'
function Test-Main {
  $m = $null
  try {
    if ([System.Threading.Mutex]::TryOpenExisting('Global\ArkRelayMain', [ref]$m)) {
      $m.Dispose(); return $true
    }
    return $false
  } catch [System.UnauthorizedAccessException] {
    return $true      # exists, held by an elevated process (snapshot.py: winerror 5)
  }
}
$task = Get-ScheduledTask -TaskPath '\ArkRelay\' -TaskName 'main' -ErrorAction SilentlyContinue
$wd = Get-Service ArkRelayWatchdog -ErrorAction SilentlyContinue
$estopMarker = 'C:\ProgramData\ark-relay\watchdog-stopped.txt'
function Test-EstopMarker {
  (Test-Path -LiteralPath $estopMarker) -and ((Get-Content -LiteralPath $estopMarker -Raw -ErrorAction SilentlyContinue) -match '^estop\b')
}
$pkg = [bool]($task -or $wd)
PSFN
)

relay_layout() {
  local out
  out=$(run_ps "$PS_PKG
if (\$pkg) { 'LAYOUT=pkg' } else { 'LAYOUT=missing' }" | tr -d '\r')
  sed -n 's/^LAYOUT=//p' <<<"$out" | head -1
}

# Stop the installed relay and lock it across reboots:
# 1) Write watchdog-stopped.txt (`estop <timestamp>`) so the relay never restarts the
#    watchdog, and deploy-relay.sh / dispatch see the machine as stopped by estop.
# 2) Set ArkRelayWatchdog StartType=Disabled and stop it (wait up to 30 s).
# 3) Disable scheduled tasks `\ArkRelay\main` and `AUTO-MAS_AutoStart`, stop `launch.py`
#    and end `\ArkRelay\main` if still alive.
# Every step is read back (MARKER/WATCHDOG/WATCHDOG_START/MAIN_TASK/MAIN/MAS_TASK lines);
# the bash side treats anything but the locked value as a failed lock.
PS_PKG_STOP="$PS_PKG
New-Item -ItemType Directory -Force -Path 'C:\\ProgramData\\ark-relay' -EA SilentlyContinue | Out-Null
Set-Content -Path 'C:\\ProgramData\\ark-relay\\watchdog-stopped.txt' -Value ('estop ' + (Get-Date -Format s)) -EA SilentlyContinue
Write-Output ('MARKER=' + \$(if (Test-EstopMarker) { 'SET' } else { 'MISSING' }))
if (\$wd) {
  Set-Service -Name ArkRelayWatchdog -StartupType Disabled -EA SilentlyContinue
  if (\$wd.Status -ne 'Stopped') {
    & sc.exe stop ArkRelayWatchdog | Out-Null
    try { \$wd.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30)) } catch {}
  }
  \$wd = Get-Service ArkRelayWatchdog -EA SilentlyContinue
}
Write-Output ('WATCHDOG=' + \$(if (\$wd) { \$wd.Status } else { 'NOTFOUND' }))
Write-Output ('WATCHDOG_START=' + \$(if (\$wd) { \$wd.StartType } else { 'NOTFOUND' }))
# An update's restart helper (launch.py relaunch, pkg_layout.restart_soon) would start
# the relay again once it has stopped: end it first.
Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" -EA SilentlyContinue |
  Where-Object { \$_.CommandLine -like '*launch.py*relaunch*' } |
  ForEach-Object { Stop-Process -Id \$_.ProcessId -Force -EA SilentlyContinue; Write-Output ('HELPER_ENDED=' + \$_.ProcessId) }
if (\$task) {
  Disable-ScheduledTask -TaskPath '\\ArkRelay\\' -TaskName 'main' -EA SilentlyContinue | Out-Null
  \$pyw = \$task.Actions[0].Execute.Trim().Trim('\"')
  \$py = Join-Path (Split-Path \$pyw) 'python.exe'
  \$launch = \$task.Actions[0].Arguments.Trim().Trim('\"')
  & \$py \$launch stop 2>&1 | Out-Null
  Write-Output ('STOP_RC=' + \$LASTEXITCODE)
}
if (Test-Main) {
  & schtasks.exe /end /tn '\\ArkRelay\\main' 2>&1 | Out-Null
  for (\$i = 0; \$i -lt 10 -and (Test-Main); \$i++) { Start-Sleep -Seconds 1 }
  Write-Output 'ENDED'
}
\$taskAfter = Get-ScheduledTask -TaskPath '\\ArkRelay\\' -TaskName 'main' -EA SilentlyContinue
Write-Output ('MAIN_TASK=' + \$(if (\$taskAfter) { \$taskAfter.State } else { 'NOTFOUND' }))
Write-Output ('MAIN=' + \$(if (Test-Main) { 'RUNNING' } else { 'STOPPED' }))
\$masTask = Get-ScheduledTask -TaskName 'AUTO-MAS_AutoStart' -EA SilentlyContinue
if (\$masTask) {
  Disable-ScheduledTask -TaskName 'AUTO-MAS_AutoStart' -EA SilentlyContinue | Out-Null
  \$masTask = Get-ScheduledTask -TaskName 'AUTO-MAS_AutoStart' -EA SilentlyContinue
}
Write-Output ('MAS_TASK=' + \$(if (\$masTask) { \$masTask.State } else { 'NOTFOUND' }))"

# Back on: remove the estop marker, re-enable scheduled tasks BEFORE starting services,
# set ArkRelayWatchdog StartType=Automatic BEFORE starting it, then run `\ArkRelay\main`.
PS_PKG_START="$PS_PKG
Remove-Item -Path 'C:\\ProgramData\\ark-relay\\watchdog-stopped.txt' -Force -EA SilentlyContinue
Write-Output ('MARKER=' + \$(if (Test-Path -LiteralPath \$estopMarker) { 'LEFT' } else { 'GONE' }))
if (\$task) {
  Enable-ScheduledTask -TaskPath '\\ArkRelay\\' -TaskName 'main' -EA SilentlyContinue | Out-Null
}
\$masTask = Get-ScheduledTask -TaskName 'AUTO-MAS_AutoStart' -EA SilentlyContinue
if (\$masTask) {
  Enable-ScheduledTask -TaskName 'AUTO-MAS_AutoStart' -EA SilentlyContinue | Out-Null
  \$masTask = Get-ScheduledTask -TaskName 'AUTO-MAS_AutoStart' -EA SilentlyContinue
}
Write-Output ('MAS_TASK=' + \$(if (\$masTask) { \$masTask.State } else { 'NOTFOUND' }))
if (\$wd) {
  Set-Service -Name ArkRelayWatchdog -StartupType Automatic -EA SilentlyContinue
  & sc.exe start ArkRelayWatchdog 2>&1 | Out-Null
  try { \$wd.WaitForStatus('Running', [TimeSpan]::FromSeconds(20)) } catch {}
  \$wd = Get-Service ArkRelayWatchdog -EA SilentlyContinue
}
Write-Output ('WATCHDOG=' + \$(if (\$wd) { \$wd.Status } else { 'NOTFOUND' }))
Write-Output ('WATCHDOG_START=' + \$(if (\$wd) { \$wd.StartType } else { 'NOTFOUND' }))
if (\$task) { & schtasks.exe /run /tn '\\ArkRelay\\main' 2>&1 | Out-Null; Write-Output ('MAIN_RUN_RC=' + \$LASTEXITCODE) }
for (\$i = 0; \$i -lt 20 -and -not (Test-Main); \$i++) { Start-Sleep -Seconds 1 }
\$taskAfter = Get-ScheduledTask -TaskPath '\\ArkRelay\\' -TaskName 'main' -EA SilentlyContinue
Write-Output ('MAIN_TASK=' + \$(if (\$taskAfter) { \$taskAfter.State } else { 'NOTFOUND' }))
Write-Output ('MAIN=' + \$(if (Test-Main) { 'RUNNING' } else { 'STOPPED' }))"

list_ps="$PS_TARGETS
Get-Targets '$PATTERN' | ForEach-Object { '  ' + \$_.ProcessName + '  pid=' + \$_.Id }
'LIST_DONE'"

# What still runs, one line each. LIST_DONE is the proof the listing ran to the end: an ssh that
# failed or a pwsh that never started gives no lines either, and until 12-05 that read as
# 「✅ 进程干净了」 (Gemini B P0-7). Not reached = return 1, said on stderr.
list_targets() {
  local out rc=0
  out=$(run_ps "$list_ps") || rc=$?
  out=$(tr -d '\r' <<<"$out")
  if [[ "$rc" != 0 ]] || ! grep -q '^LIST_DONE$' <<<"$out"; then
    echo "  ❌ 问不到游戏机上在跑什么（ssh rc=${rc}）：" >&2
    tail -3 <<<"$out" | sed 's/^/    /' >&2
    return 1
  fi
  grep -v '^LIST_DONE$' <<<"$out" || true
}

# 杀一层，然后原地等它真的消失（最多 ~6 秒），再返回。
# 「发了 Stop-Process」不等于「它死了」；不等就进下一层，等于没分层。
# PowerShell 侧**只输出 ASCII**，中文一律由 bash 这边打印。
# 2026-08-26 实测：中文经过 936 的控制台必然变成 `[MAS] ��ȷ��ȫ���˳�`，
# 而红按钮是应急工具，输出看不懂等于没有输出。
# 约定的机器可读行：KILL <名字> <pid> / NONE / GONE / STUCK <名字> <pid>
mk_kill_tier() {
  local re="$1"
  cat <<PSEOF
$PS_TARGETS
\$re = '$re'
\$hit = Get-Targets \$re
if (-not \$hit) { Write-Output 'NONE' }
foreach (\$p in \$hit) {
  Write-Output ('KILL ' + \$p.ProcessName + ' ' + \$p.Id)
  Stop-Process -Id \$p.Id -Force -ErrorAction SilentlyContinue
}
for (\$i = 0; \$i -lt 12; \$i++) {
  \$left = Get-Targets \$re
  if (-not \$left) { Write-Output 'GONE'; break }
  Start-Sleep -Milliseconds 500
}
foreach (\$p in (Get-Targets \$re)) {
  Write-Output ('STUCK ' + \$p.ProcessName + ' ' + \$p.Id)
}
Write-Output 'TIER_DONE'
PSEOF
}

# 把上面那些 ASCII 行翻成中文。杀不掉的返回 1；没连上、或那段 PowerShell 没跑完（没有 TIER_DONE）返回 2。
kill_tier() {
  local re="$1" label="$2" out rc=0 ssh_rc=0
  # 必须 tr -d '\r'：Windows 行尾会让 `NONE\r` / `GONE\r` 匹配不上 case 分支，
  # 于是那两层一行都不打印，看着像「什么都没发生」。KILL 那行反而正常，
  # 因为 \r 挂在最后一个字段（pid）上，动词没被污染——这种半哑的失败最难发现。
  out=$(run_ps "$(mk_kill_tier "$re")") || ssh_rc=$?
  out=$(tr -d '\r' <<<"$out")
  if [[ "$ssh_rc" != 0 ]] || ! grep -q '^TIER_DONE$' <<<"$out"; then
    echo "  [$label] ❌ 这一层没做成：连不上游戏机或命令没跑完（ssh rc=${ssh_rc}）" >&2
    tail -2 <<<"$out" | sed 's/^/    /' >&2
    return 2
  fi
  while IFS=' ' read -r verb nm pid; do
    case "$verb" in
      KILL)  echo "  [$label] 已终止 $nm (pid=$pid)" ;;
      NONE)  echo "  [$label] 本来就没有在跑" ;;
      GONE)  echo "  [$label] 已确认全部退出" ;;
      STUCK) echo "  [$label] ⚠️ 杀不掉 $nm (pid=$pid)"; rc=1 ;;
    esac
  done <<<"$out"
  return $rc
}

# ── 只看不动 ────────────────────────────────────────────────
if [[ "$MODE" == "list" ]]; then
  echo "== 现在在跑的（匹配红按钮清单）=="
  out=$(list_targets) || exit 4
  if [[ -z "${out// /}" ]]; then echo "  （没有）"; else echo "$out"; fi
  exit 0
fi

# ── 恢复：中继服务 + 队列定时 ───────────────────────────────
# 每一步都按机器回报的真实状态判成败；有一步没恢复好，最后退出码非零（照样把后面能恢复的恢复完）。
if [[ "$MODE" == "restore" ]]; then
  RESTORE_BAD=0
  echo "-- 先把中继拉回来（红按钮停过它，不恢复就再也收不到任何通知）--"
  LAYOUT=$(relay_layout)
  case "$LAYOUT" in
    pkg) : ;;
    missing) echo "  ❌ 机器上既没有中继计划任务 \\ArkRelay\\main 也没有看门服务，安装版中继没装，拉不回来" >&2; RESTORE_BAD=1 ;;
    *) echo "  ⚠️ 没问到机器上中继装没装，照安装版拉起（老服务 10-11 已退役）" >&2 ;;
  esac
  st=$(run_ps "$PS_PKG_START" | tr -d '\r')
  case "$(sed -n 's/^MARKER=//p' <<<"$st")" in
    GONE) echo "  ✅ 急停标记已删" ;;
    *) echo "  ❌ 急停标记 watchdog-stopped.txt 没删掉（$(sed -n 's/^MARKER=//p' <<<"$st" | head -1)）——中继不会再拉看门，部署也会当它还在急停" >&2; RESTORE_BAD=1 ;;
  esac
  wd_start=$(sed -n 's/^WATCHDOG_START=//p' <<<"$st")
  case "$wd_start" in
    Automatic|NOTFOUND) echo "  ✅ 看门服务开机自启已恢复（${wd_start}）" ;;
    *) echo "  ❌ 看门服务开机自启未恢复为 Automatic（${wd_start:-空}）" >&2; RESTORE_BAD=1 ;;
  esac
  if grep -q '^WATCHDOG=Running' <<<"$st"; then
    echo "  ✅ 看门服务已在运行"
  elif grep -q '^WATCHDOG=NOTFOUND' <<<"$st"; then
    echo "  · 看门服务没装（只有计划任务）"
  else
    echo "  ❌ 看门服务没起来（$(sed -n 's/^WATCHDOG=//p' <<<"$st")）——中继再退出就没人拉了" >&2; RESTORE_BAD=1
  fi
  main_task=$(sed -n 's/^MAIN_TASK=//p' <<<"$st")
  case "$main_task" in
    Ready|Running) echo "  ✅ 中继计划任务已恢复启用（${main_task}）" ;;
    *) echo "  ❌ 中继计划任务 \\ArkRelay\\main 未恢复启用（${main_task:-空}）" >&2; RESTORE_BAD=1 ;;
  esac
  main_rc=$(sed -n 's/^MAIN_RUN_RC=//p' <<<"$st")
  [[ -z "$main_rc" || "$main_rc" == "0" ]] || { echo "  ❌ schtasks /run \\ArkRelay\\main 返回 ${main_rc}" >&2; RESTORE_BAD=1; }
  mas_task=$(sed -n 's/^MAS_TASK=//p' <<<"$st")
  case "$mas_task" in
    Ready|Running) echo "  ✅ AUTO-MAS 计划任务已恢复启用（${mas_task}）" ;;
    *) echo "  ❌ AUTO-MAS_AutoStart 计划任务未恢复启用（${mas_task:-空}）" >&2; RESTORE_BAD=1 ;;
  esac
  case "$st" in
    *MAIN=RUNNING*) echo "  ✅ 中继（安装版）已在运行" ;;
    *) echo "  ❌ 中继（安装版）没起来，通知链路是断的，必须人工看一眼" >&2; RESTORE_BAD=1 ;;
  esac
  # 中继要等 180 秒（REVIVE_FIRST_WAIT）才会去救 AUTO-MAS，而队列 API 就住在
  # AUTO-MAS 里。2026-08-26 第一版 --restore 启动中继后立刻调 API，必然超时失败。
  # 直接踢它的计划任务——中继内部 `_revive_automas()` 也是这么干的，不用干等。
  echo "-- 拉起 AUTO-MAS（不等中继那 180 秒）--"
  if mas_run=$("${SSH[@]}" "$USER_AT" 'schtasks /run /tn AUTO-MAS_AutoStart' 2>&1); then
    echo "  ✅ 已踢 AUTO-MAS_AutoStart"
  else
    echo "  ❌ schtasks /run /tn AUTO-MAS_AutoStart 失败：$(tr -d '\r' <<<"$mas_run" | tail -2)" >&2
    RESTORE_BAD=1
  fi
  MAS_UP=0
  for _ in $(seq 1 30); do
    if curl -sf --max-time 4 -X POST -H 'Content-Type: application/json' -d '{}' \
         "$API/api/queue/get" >/dev/null 2>&1; then MAS_UP=1; break; fi
    sleep 4
  done
  if [[ "$MAS_UP" == "1" ]]; then
    echo "  ✅ AUTO-MAS 已就绪（API 能应答了）"
  else
    echo "  ❌ 等了两分钟 AUTO-MAS 的 API 还是不通，队列恢复不了" >&2
    echo "     手动看一眼：ssh $USER_AT 'schtasks /run /tn AUTO-MAS_AutoStart'" >&2
    exit 9
  fi

  echo "-- 再恢复队列定时 --"
  "$MAC_PY" - "$API" <<'PY'
import json, sys, urllib.request
API = sys.argv[1]
def post(p, b):
    r = urllib.request.Request(API + p, data=json.dumps(b).encode(),
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=20) as x:
        return json.loads(x.read().decode())
try:
    q = post("/api/queue/get", {})
    bad = []
    for uid, cfg in q["data"].items():
        cfg["Info"]["TimeEnabled"] = True
        r = post("/api/queue/update", {"queueId": uid, "data": cfg})
        if str(r.get("status", "success")).lower() != "success":
            bad.append(f"{cfg['Info']['Name']}（{r.get('message', r)}）")
    # 读回为准：写入回了成功也要看它真的变成 True 没有
    for uid, cfg in post("/api/queue/get", {})["data"].items():
        on = cfg["Info"].get("TimeEnabled") is True
        print(f"  {cfg['Info']['Name']}  定时启用 = {cfg['Info'].get('TimeEnabled')}")
        if not on:
            bad.append(f"{cfg['Info']['Name']}（读回仍是 {cfg['Info'].get('TimeEnabled')}）")
except Exception as e:
    sys.exit(f"✗ 连不上 MAS 或它回的不对（{type(e).__name__}: {e}）")
if bad:
    sys.exit("✗ 这些队列定时没恢复：" + "；".join(bad))
PY
  q_rc=$?
  if [[ "$RESTORE_BAD" != "0" ]]; then
    echo "  ❌ 恢复没做全（上方有 ❌ 项），必须人工看一眼" >&2
    exit 1
  fi
  exit "$q_rc"
fi

# ── 停 ──────────────────────────────────────────────────────
echo "== 红按钮：停止一切（顺序 中继 → MAS → 脚本 → 游戏）=="
# 队列定时必须**趁 MAS 还活着**关——它的 API 就住在 AUTO-MAS 里，人一杀就调不通了。
# 2026-08-26 第一次实测时这段排在杀进程之后，于是每次都超时失败，
# 还照样打印「队列定时已关闭」——**谎报**。现在提到最前面，并且如实汇报成败。
QUEUE_OFF="skipped"
if [[ "$KEEP_QUEUE" == "0" ]]; then
  echo "-- 先关队列定时（趁 MAS 还在，它的 API 在 MAS 里）--"
  "$MAC_PY" - "$API" <<'PYQ'
import json, sys, urllib.request
API = sys.argv[1]
def post(p, b):
    r = urllib.request.Request(API + p, data=json.dumps(b).encode(),
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=8) as x:
        return json.loads(x.read().decode())
try:
    q = post("/api/queue/get", {})
    bad = []
    for uid, cfg in q["data"].items():
        cfg["Info"]["TimeEnabled"] = False
        r = post("/api/queue/update", {"queueId": uid, "data": cfg})
        if str(r.get("status", "success")).lower() != "success":
            bad.append(f"{cfg['Info']['Name']}（{r.get('message', r)}）")
    # 读回为准：只有读回确实是关着的才算关了
    for uid, cfg in post("/api/queue/get", {})["data"].items():
        if cfg["Info"].get("TimeEnabled") is False:
            print(f"  [队列] {cfg['Info']['Name']} 定时已关（已读回确认）")
        else:
            bad.append(f"{cfg['Info']['Name']}（读回仍是 {cfg['Info'].get('TimeEnabled')}）")
except Exception as exc:                     # 一行话，不许甩 traceback
    print(f"  [队列] 关不掉（{type(exc).__name__}）——MAS 可能已经不在了",
          file=sys.stderr)
    sys.exit(1)
if bad:
    print("  [队列] 这些没关掉：" + "；".join(bad), file=sys.stderr)
    sys.exit(1)
PYQ
  # shellcheck disable=SC2181  # 上面是一整段 heredoc 送进 Python，退出码只能这样接
  if [ $? -eq 0 ]; then QUEUE_OFF="done"; else QUEUE_OFF="failed"; fi
fi


# ⓪ 2026-08-26 从 relay.log 里挖出来的：**中继会把 AUTO-MAS 救活。**
#
#   09:28:13 WARNING ark.service  AUTO-MAS 后端退出了
#   09:28:13 WARNING ark.service  AUTO-MAS 后端不在，正在拉起（第 1 次）
#   09:29:06 INFO    ark.service  AUTO-MAS 已启动，进程句柄已挂上
#
# service.py 里 `_revive_automas()` 是**无条件调用**的，没有任何 debug 门控
# （调试模式只管「不关机、不报漏跑」，不管这个）。它还挂了进程句柄 + WMI
# 事件订阅专门盯着 AUTO-MAS 退没退，所以杀掉后几十秒就回来。
#
# 事故当天我以为是 MAS 自己复活，其实是中继救的。**不先停中继，这个红按钮是废的。**
# 代价：停了中继就没有任何通知了（包括「机器出事」的通知），所以 --restore 必须拉回来。
# The installed relay runs the same service code, _revive_automas included
# (relay/app_main.py: service.ArkRelayService.main), so the same reason holds.
LAYOUT=$(relay_layout)
LOCK_FAILED=0
case "$LAYOUT" in
  pkg) : ;;
  missing) echo "  [中继] 机器上没装安装版中继（计划任务和看门服务都没有），照样写急停标记、锁 AUTO-MAS 自启" ;;
  *) echo "  [中继] ⚠️ 没问到机器上中继装没装，按安装版停" >&2 ;;
esac
echo "-- ⓪ 中继（安装版：禁用并停看门服务，禁用计划任务并停主程序，跨重启硬锁）--"
st=$(run_ps "$PS_PKG_STOP" | tr -d '\r')
case "$(sed -n 's/^MARKER=//p' <<<"$st")" in
  SET) echo "  [急停标记] watchdog-stopped.txt 已写" ;;
  *) echo "  [急停标记] ⚠️ watchdog-stopped.txt 没写进去——中继会把看门服务拉回来" >&2; LOCK_FAILED=1 ;;
esac
case "$(sed -n 's/^WATCHDOG=//p' <<<"$st")" in
  Stopped)  echo "  [看门] 已确认停止" ;;
  NOTFOUND) echo "  [看门] 没装（只有计划任务）" ;;
  *)        echo "  [看门] ⚠️ 没停下（$(sed -n 's/^WATCHDOG=//p' <<<"$st")）——30 秒内可能又把中继拉起来" >&2; LOCK_FAILED=1 ;;
esac
wd_start=$(sed -n 's/^WATCHDOG_START=//p' <<<"$st")
case "$wd_start" in
  Disabled|NOTFOUND) echo "  [看门] 跨重启硬锁已就绪（StartType=${wd_start}）" ;;
  *) echo "  [看门] ⚠️ 未能禁用开机自启（StartType=${wd_start:-空}），重启后会自启" >&2; LOCK_FAILED=1 ;;
esac
grep -q '^ENDED' <<<"$st" && echo "  [中继] 正常停止没停下，已直接结束计划任务"
main_task=$(sed -n 's/^MAIN_TASK=//p' <<<"$st")
case "$main_task" in
  Disabled|NOTFOUND) echo "  [中继计划任务] \\ArkRelay\\main 已禁用（跨重启硬锁）" ;;
  *) echo "  [中继计划任务] ⚠️ 未能禁用 \\ArkRelay\\main（状态=${main_task:-空}），重启后会自启" >&2; LOCK_FAILED=1 ;;
esac
mas_task=$(sed -n 's/^MAS_TASK=//p' <<<"$st")
case "$mas_task" in
  Disabled|NOTFOUND) echo "  [AUTO-MAS 计划任务] AUTO-MAS_AutoStart 已禁用（跨重启硬锁）" ;;
  *) echo "  [AUTO-MAS 计划任务] ⚠️ 未能禁用 AUTO-MAS_AutoStart（状态=${mas_task:-空}），重启后会自启" >&2; LOCK_FAILED=1 ;;
esac
case "$st" in
  *MAIN=STOPPED*) echo "  [中继] 已确认停止" ;;
  *) echo "  [中继] ⚠️ 没停下——它会把 AUTO-MAS 救活，下面杀完可能又回来" >&2; LOCK_FAILED=1 ;;
esac

# 每一层的成败都记下（不再 `|| true` 吞掉）；进程到底停没停，以最后那次「最终确认」为准。
KILL_BAD=0
echo "-- ① AUTO-MAS（编排器，杀在中继之后，否则会被救活）--"
kill_tier "$TIER1_MAS" "MAS" || KILL_BAD=1

echo "-- ② 脚本（MAA / MaaEnd / OK-WW）--"
kill_tier "$TIER2_SCRIPT" "脚本" || KILL_BAD=1

echo "-- ③ 游戏（终末地 / 鸣潮 / 库洛启动器）--"
kill_tier "$TIER3_GAME" "游戏" || KILL_BAD=1

# 收尾再扫一遍全清单：万一 ① 死之前恰好拉起了什么，这一轮兜掉。
echo "-- ④ 兜底复扫（防止 ① 咽气前又拉起了东西）--"
kill_tier "$PATTERN" "兜底" || KILL_BAD=1


echo "-- 最终确认 --"
if ! left=$(list_targets); then
  echo "  ❌ 最终确认做不了（问不到机器），不能说停干净了——再跑一次，或人工看一眼" >&2
  exit 4
fi
if [[ -z "${left// /}" ]]; then
  echo "  ✅ 进程干净了，一个都没剩"
  [[ "$KILL_BAD" == "0" ]] || echo "  · 上面有一层没做成，但最终确认已经一个都不剩"
  case "$QUEUE_OFF" in
    done)    echo "  ⚠️  队列定时已关闭 —— 恢复用 scripts/mac/estop.sh --restore" ;;
    failed)  echo "  ❌ 队列定时**没能关掉**。现在没进程在跑，但下次 MAS 起来会照常触发。" >&2 ;;
    skipped) echo "  · 队列定时未改动（--keep-queue）" ;;
  esac
  echo "  · 中继已停且已挂跨重启硬锁 —— 通知链路是断的，恢复用 scripts/mac/estop.sh --restore"
  STOP_BAD=0
  if [[ "$LOCK_FAILED" != "0" ]]; then
    echo "  ❌ 跨重启硬锁未完全生效（上方有 ⚠️ 项），重启后可能自启，请排查权限" >&2
    STOP_BAD=1
  fi
  [[ "$QUEUE_OFF" == "failed" ]] && STOP_BAD=1
  exit "$STOP_BAD"
fi
echo "  ❌ 还有残留："
echo "$left"
echo "  再跑一次这个脚本；仍然杀不掉就是权限问题，需要人工介入。"
exit 1
