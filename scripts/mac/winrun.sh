#!/usr/bin/env bash
# Run a command on the game machine, or fetch a file, without corrupting Chinese.
#
# The Windows console is codepage 936 (GBK) and Windows PowerShell 5.1 reads
# files as ANSI unless told otherwise. So a UTF-8 file printed by a remote
# command is already destroyed before it reaches the wire, and "pipe it through
# iconv" is worse than useless because some output is already UTF-8 - decoding
# that twice shreds it silently. On 2026-08-23 that produced two drop names
# invented out of broken bytes and reported as fact.
#
# Rules this enforces:
#   * a file's contents are fetched as bytes, never printed by a remote command
#   * a command's output is written to a UTF-8 file on the machine, then copied
#   * no Chinese ever appears on a command line
#
#   scripts/mac/winrun.sh 'dir C:\ProgramData'          # cmd
#   scripts/mac/winrun.sh --ps 'Get-Process MAA'        # PowerShell
#   scripts/mac/winrun.sh --put <本地文件> 'D:\path\file'  # 放一个文件上去
#   scripts/mac/winrun.sh --get 'D:\path\file.json'      # a file, verbatim
#   scripts/mac/winrun.sh --get-safe 'D:\path\file.json' # 同上但遮蔽密钥，
#       只在内容要贴进 issue 或公开仓库时才需要
#   scripts/mac/winrun.sh --py  local.py [args...]      # 在 session 0 跑（够用就用它）
#   scripts/mac/winrun.sh --py1 local.py [args...]      # 在**交互桌面会话**里跑
#       —— 要看屏幕、要枚举窗口、要启动图形程序，必须用 --py1
#
# Use --py for anything longer than one line. A command typed inline crosses
# bash quoting, ssh, PowerShell and sometimes cmd, and each layer gets its own
# turn at the quotes; a PowerShell string containing '' ends the surrounding
# bash string instead. That has cost this project several wasted round trips.
# Shipping the script as a file means no layer has to parse it at all.
set -euo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
MAC_PY="${MAC_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$MAC_PY" ]; then
  echo "winrun: 找不到最新版 Homebrew Python（${MAC_PY}），拒绝回退系统旧版" >&2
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

# 远端脚本的**硬墙钟上限**（秒）。ConnectTimeout 只管建连接，管不了脚本跑多久，
# 所以 2026-08-26 一个全盘 rglob 在远端跑了十分钟，期间用户完全插不上手。
# 用户当场的要求：「你这超时10分钟，我在中间根本都没办法阻止你」。
# 默认压到 120 秒；真需要更久的活儿必须显式 --timeout N 说出来。
WINRUN_TIMEOUT="${WINRUN_TIMEOUT:-120}"
if [ "${1:-}" = "--timeout" ]; then
  WINRUN_TIMEOUT="${2:?--timeout 后面要跟秒数}"
  case "$WINRUN_TIMEOUT" in ''|*[!0-9]*) echo "--timeout 必须是数字" >&2; exit 2 ;; esac
  shift 2
fi

# 第 1 层断电硬锁（08:40:00–08:45:59 CST 禁止向游戏机发任何远程命令，返回 RC=78；
# dry-run 离线闸门自测不碰游戏机，放行）。
if [ -z "${WINRUN_DRY_RUN:-}" ]; then
  ARK_PC_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/powercut-guard.sh"
  if [ -f "$ARK_PC_LIB" ]; then
    # shellcheck source=lib/powercut-guard.sh
    . "$ARK_PC_LIB"
    ark_powercut_guard 1 "winrun.sh" || exit $?
  fi
fi

# 游戏机地址只从 lib/host_env.sh 取（唯一出处）；找不到就大声报错退出，不猜地址
ARK_HOST_ENV_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/host_env.sh"
if [ ! -f "$ARK_HOST_ENV_LIB" ]; then
  echo "winrun.sh: 找不到 ${ARK_HOST_ENV_LIB}（游戏机地址的唯一出处），不知道该连哪台机器" >&2
  exit 1
fi
# shellcheck source=lib/host_env.sh
. "$ARK_HOST_ENV_LIB"
HOST="$ARK_GAME_HOST"
USER_AT="Administrator@${HOST}"
BUSY_NAMES='MAA,MaaEnd,Endfield,ok-ww,Client-Win64-Shipping,dnplayer'
# 关机守卫是必需的：找不到就什么都不跑（原来找不到时整段守卫静默跳过，关机命令畅通无阻）。
ARK_SG_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/shutdown-guard.sh"
if [ ! -f "$ARK_SG_LIB" ]; then
  echo "winrun.sh: 找不到 ${ARK_SG_LIB}（关机守卫），不跑任何远程命令" >&2
  exit 5
fi
# shellcheck source=lib/shutdown-guard.sh
. "$ARK_SG_LIB"

# 连接复用。一次 winrun 里要开五六条 ssh/scp，每条重新握手＋认证要一两秒；
# 跨境链路更明显。ControlMaster 让后面的都走第一条已经建好的通道，
# ControlPersist 让通道在脚本结束后还留一会儿，**连着敲的下一条 winrun
# 也蹭得上**——手动驱动游戏界面时一步一截图，这一项就是快慢的分水岭。
# 路径按主机名固定（不带 $$），deploy-relay.sh 用的是同一套写法。
# 连接复用交给 ~/.ssh/config 里的 `Host ins` 那一段（ControlMaster/ControlPath/
# ControlPersist 都在那儿）。**这里不许再自带 ControlPath**：自带等于另开一条主连接，
# 和别的脚本、和我在命令行随手敲的 ssh 各连各的。2026-09-08 实测：不共享每次握手
# 2.3 秒，共享之后 0.37 秒——跨境每个远程操作都要先付这笔钱，一天付几百次。
# 数组不能是空的：macOS 自带 bash 3.2 下，`set -u` 遇到空数组展开会报
# unbound variable。放一个无害的默认超时占位。
SSH_OPTS=(-o ConnectTimeout=30)
STRIP='import sys;d=open(sys.argv[1],"rb").read();d=d[3:] if d.startswith(b"\xef\xbb\xbf") else d;sys.stdout.write(d.decode("utf-8","replace").replace("\r\n","\n"))'

# 在游戏机上跑一段 PowerShell，不经过任何一层引号解析。
#
# 为什么必须这样：一条内联命令要穿过 bash → ssh → cmd → PowerShell 四层，
# 每层都要啃一遍引号。2026-08-26 光这一个原因就炸了五次，
# 包括 `'Wuthering' 不是内部或外部命令`，以及本文件里清理残留那一行。
# base64 之后管道里只有 A-Za-z0-9+/=，没有任何一层需要解析它。
#
# 一律用最新版 pwsh 7：PowerShell 5.1 默认不是 UTF-8 且已被禁用，找不到 pwsh 7 直接 fail-closed 报错退出（RC=127），严禁退回 5.1。
# 送出去之前先看一眼脚本本身。全盘扫描是**在远端**烧时间，本地看不见进度，
# 而且十有八九一无所获——CLAUDE.md 里「不许全盘 rglob」这条已经被违反两次。
# 真要扫，在文件里写一行 `# winrun: allow-scan` 明示，别让它默默发生。
preflight_scan_check() {
  local f="$1"
  grep -q '# winrun: allow-scan' "$f" && return 0
  local hits
  # 盘符根目录：反斜杠、正斜杠、没斜杠、单双引号、带不带 r 前缀，全都算。
  # 2026-08-27 闸门自检发现：原来的规则只认 Path("C:\\")，
  # 一个 Path("C:/") 就能大摇大摆穿过去——闸门看着在，其实拦不住。
  local root_pat='(Path|os\.walk)\(\s*r?["'"'"']([A-Za-z]:[\\/]{0,2}|/|~)["'"'"']'
  local sys_pat='["'"'"'][A-Za-z]:[\\/](Windows|Users|Program Files|ProgramData)'
  hits=$(grep -nE 'rglob|os\.walk|glob\.glob' "$f" \
         | grep -viE 'logs|configs|history|screenshots|state|\bsrc\b|working' \
         | grep -iE "$root_pat|$sys_pat|Path\.home\(\)" \
         || true)
  [ -z "$hits" ] && return 0
  echo "winrun: 拒绝发送——这个脚本像是要在远端做全盘/系统目录扫描：" >&2
  sed 's/^/        /' <<<"$hits" >&2
  echo "        改成从配置或代码里读确切路径；确实要扫就在脚本里加一行" >&2
  echo "        # winrun: allow-scan   并配 --timeout <秒数>" >&2
  return 1
}

# 自己拼时间戳过滤是今晚重复最多的错（3 次）：拿本机（东京）的日期去比
# 机器（北京）的日志，跨零点还会差一整天；而且字典序比较会让没有时间戳的
# traceback 续行全部漏出来。arklog.since() 两个坑都堵了，所以别再手写。
preflight_timefilter_check() {
  local f="$1"
  grep -q '# winrun: allow-raw-timefilter' "$f" && return 0
  local hits
  hits=$(grep -nE '\[:1[0-9]\][[:space:]]*[<>]|\[:19\]|datetime\.now\(\)|date\.today\(\)' "$f" \
         | grep -vE 'arklog' || true)
  [ -z "$hits" ] && return 0
  echo "winrun: 拒绝发送——这个脚本在自己拼时间过滤／取本机时间：" >&2
  sed 's/^/        /' <<<"$hits" >&2
  echo "        改用已经送到机器上的 arklog：" >&2
  echo "          from arklog import since, summarise, mtime, OKWW_LOG" >&2
  echo "          lines = since(OKWW_LOG, \"21:06\")" >&2
  echo "        真有理由自己写就在脚本里加一行 # winrun: allow-raw-timefilter" >&2
  return 1
}

run_remote_ps() {
  local b64
  b64=$(printf '%s' "$1" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')
  # 严格只用 PowerShell 7（pwsh.exe），找不到即 fail-closed 报错，零 5.1 回退
  ssh "${SSH_OPTS[@]}" -o ConnectTimeout="${2:-30}" "$USER_AT" \
    "if exist \"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" (\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -EncodedCommand $b64) else (echo WINRUN_NO_PWSH7 >&2 & exit /b 127)" \
    2>/dev/null
}

if [ "${1:-}" = "--put" ]; then
  # 往机器上放一个文件。**存在的唯一理由是不让我再手拼 scp**：
  # 2026-08-27 我手写 `scp ... herclyon@<ip>:...`，远端用户其实是
  # Administrator，于是连着两次 `scp: Connection closed`，
  # 而我把「没传上去」当成了「传上去了」，测的是旧代码还以为修复没生效。
  # 用户名、超时、反斜杠转正斜杠，这里一次性管掉。
  LOCAL="${2:?用法: winrun.sh --put <本地文件> '<远端路径>'}"
  REMOTE="${3:?用法: winrun.sh --put <本地文件> '<远端路径>'}"
  [ -f "$LOCAL" ] || { echo "找不到 $LOCAL" >&2; exit 1; }
  DEST="$(printf '%s' "$REMOTE" | tr '\\' '/')"
  # 父目录不存在时 scp 只会失败，不会替你建。deploy-relay.sh 早就单独处理过
  # 这件事，`--put` 却没有——同一个坑不该在两个地方各修一次。
  PARENT="${DEST%/*}"
  if [ "$PARENT" != "$DEST" ]; then
    MK_B64=$(printf '%s' "New-Item -ItemType Directory -Force -Path '${PARENT}' | Out-Null" \
             | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')
    MK_ERR=$(ssh "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$USER_AT" \
      "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -EncodedCommand ${MK_B64}" 2>&1 >/dev/null) || {
      echo "winrun --put: 远端父目录 ${PARENT} 建不起来：$(tr -d '\r' <<<"$MK_ERR" | tail -2)" >&2; exit 1; }
  fi
  scp -q "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$LOCAL" "${USER_AT}:${DEST}" || {
    echo "winrun --put: 传输失败（上面是 scp 的报错）" >&2; exit 1; }
  # 传完必须核对大小，不然「静默没传上去」这个坑还在。
  WANT=$(wc -c < "$LOCAL" | tr -d ' ')
  # 用 pwsh 7，不是 powershell 5.1；而且不内联拼 PowerShell——照规矩走 base64。
  # Absolute path, not PATH: on 2026-09-25 the machine's PATH gained an entry with a stray quote,
  # `C:\Program Files\PowerShell\7"`; cmd could not find pwsh, the size check read nothing and --put failed.
  SZ_PS="(Get-Item -LiteralPath '${DEST}').Length"
  SZ_B64=$(printf '%s' "$SZ_PS" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')
  GOT=$(ssh "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$USER_AT" \
        "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -EncodedCommand ${SZ_B64}" 2>/dev/null | tr -d '\r ')
  if [ "$WANT" != "$GOT" ]; then
    echo "winrun --put: 大小对不上（本地 ${WANT}，远端 ${GOT:-读不到}）" >&2
    exit 1
  fi
  echo "已上传 ${DEST}（${WANT} 字节，已核对）"
  exit 0
fi

if [ "${1:-}" = "--get" ] || [ "${1:-}" = "--get-safe" ]; then
  # --get 默认脱敏。泄漏过两次（WECOM_SECRET、cdkEncrypted），而转录一旦写下
  # 就收不回来，所以安全的那个必须是默认值。真要原始字节用 --get-raw，并且
  # 只在结果不会被打印出来的时候用。
  # 默认原样取回。脱敏只在内容要贴出去（issue、公开仓库）时才有意义，
  # 平时挡在中间只会碍事：配置里正常字段也可能被误伤，而且多一层要排查。
  # 要脱敏就显式用 --get-safe，或者自己管道接 scripts/mac/redact.py。
  RAW=1; [ "${1}" = "--get-safe" ] && RAW=0
  REMOTE="${2:?用法: winrun.sh --get|--get-safe '<远端文件路径>'}"
  TMP="$(mktemp)"
  scp -q "${SSH_OPTS[@]}" -o ConnectTimeout=30 "${USER_AT}:$(printf '%s' "$REMOTE" | tr '\\' '/')" "$TMP"
  if [ "$RAW" = 1 ]; then
    "$MAC_PY" -c "$STRIP" "$TMP"
  else
    "$MAC_PY" -c "$STRIP" "$TMP" | "$MAC_PY" "$(dirname "$0")/redact.py"
  fi
  rm -f "$TMP"
  exit 0
fi

if [ "${1:-}" = "--py1" ]; then
  # 和 --py 的唯一区别：脚本跑在**交互桌面会话**里，而不是 SSH 落地的 session 0。
  # 为什么需要：SSH 会话没有桌面，EnumWindows 枚举不到任何窗口、截图拿不到画面、
  # 图形程序拉起来就死。2026-08-24 为此浪费了好几个来回，一次是 MaaEnd 起不来，
  # 一次是明明满屏窗口却枚举出零个。判断依据很简单：脚本要不要"看见"或"碰到"
  # 屏幕上的东西 —— 要，就用 --py1。
  LOCAL_PY="${2:?用法: winrun.sh --py1 <本地 .py 文件> [参数...]}"
  [ -f "$LOCAL_PY" ] || { echo "找不到 $LOCAL_PY" >&2; exit 1; }
  shift 2
  # 和 --py 一样的两道发送前闸门（12-05 前 --py1 漏了这两道）
  preflight_scan_check "$LOCAL_PY" || exit 2
  preflight_timefilter_check "$LOCAL_PY" || exit 2
  # 每次调用用唯一的文件名和任务名（同 --py）：两个会话同时 --py1 时不再互相覆盖、互相杀进程。
  RUN_ID="py1-$$-$(date +%s)"
  PY1_TASK="winrun-${RUN_ID}"
  PY1_PY_WIN="C:\\ProgramData\\winrun-${RUN_ID}.py"
  PY1_PS1_WIN="C:\\ProgramData\\winrun-${RUN_ID}.ps1"
  PY1_OUT_WIN="C:\\ProgramData\\winrun-${RUN_ID}.out"
  PY1_GUARD_PS=""
  if [ -f "$ARK_SG_LIB" ]; then
    _sg_rc=0
    ark_sg_preflight py1 "winrun --py1" "$USER_AT" "$BUSY_NAMES" "$PY1_OUT_WIN" "$LOCAL_PY" "$*" || _sg_rc=$?
    { [ "$_sg_rc" = 0 ] || [ "$_sg_rc" = 10 ]; } || exit 5
    [ "$_sg_rc" = 10 ] && PY1_GUARD_PS="$ARK_SG_SNIPPET"
  fi
  if [ -n "${WINRUN_DRY_RUN:-}" ]; then
    echo "winrun: 闸门放行（dry-run，未发送）"
    exit 0
  fi
  ARGS="$*"
  TMP="$(mktemp)"
  LOCAL_PS1="$(mktemp)"
  PY1_ERR="$(mktemp)"
  trap 'rm -f "$TMP" "$LOCAL_PS1" "$PY1_ERR"' EXIT
  scp -q "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$LOCAL_PY" "${USER_AT}:$(tr '\\' '/' <<<"$PY1_PY_WIN")" \
    || { echo "winrun1: 脚本送不上机（scp 失败）" >&2; exit 3; }
  {
    printf '\xef\xbb\xbf'
    cat <<PS1EOF
\$ErrorActionPreference = "SilentlyContinue"
${PY1_GUARD_PS}
# 上一轮超时（任务注销了、python 还在跑）的残留：只收超过 6 分钟的那些，别的会话正在跑的 --py1 不碰。
Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
  Where-Object { \$_.CommandLine -like "*winrun-py1-*" -and ((Get-Date) - \$_.CreationDate).TotalSeconds -gt 360 } |
  ForEach-Object { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue }
# 动态解析游戏机现役最新 Python（优先中继无版本号运行环境，其次按注册表语义版本降序取最高版）
\$py = "C:\\Program Files\\ArkRelay\\runtime\\python\\python.exe"
if (-not (Test-Path -LiteralPath \$py)) {
  \$cand = Get-ChildItem "HKLM:\\SOFTWARE\\Python\\PythonCore\\*\\InstallPath" -ErrorAction SilentlyContinue |
    ForEach-Object {
      \$p = (Get-ItemProperty \$_.PSPath -ErrorAction SilentlyContinue).ExecutablePath
      if (\$p -and (Test-Path -LiteralPath \$p)) {
        \$verTag = (Split-Path (Split-Path \$_.PSPath -Parent) -Leaf) -replace '[^0-9.].*$', ''
        try { [pscustomobject]@{ Ver = [version]\$verTag; Exe = \$p } } catch {}
      }
    } | Sort-Object Ver -Descending | Select-Object -First 1
  if (\$cand) { \$py = \$cand.Exe }
}
# 动态解析游戏机最高版本 PowerShell 7（pwsh.exe），严禁调用 PowerShell 5.1
\$pwshExe = Get-ChildItem "HKLM:\\SOFTWARE\\Microsoft\\PowerShellCore\\InstalledVersions\\*" -ErrorAction SilentlyContinue |
  ForEach-Object {
    \$v = (Get-ItemProperty \$_.PSPath -ErrorAction SilentlyContinue).SemanticVersion
    \$d = (Get-ItemProperty \$_.PSPath -ErrorAction SilentlyContinue).InstallDir
    if (\$v -and \$d -and (Test-Path -LiteralPath (Join-Path \$d 'pwsh.exe'))) {
      try { [pscustomobject]@{ Ver = [version](\$v -replace '-.*$', ''); Exe = (Join-Path \$d 'pwsh.exe') } } catch {}
    }
  } | Sort-Object Ver -Descending | Select-Object -First 1 -ExpandProperty Exe
if (-not \$pwshExe) { \$pwshExe = Join-Path \$PSHOME 'pwsh.exe' }
# 脚本自己的退出码写在输出最后一行（[winrun-rc] N，同 --py 的暗号），本地取出来原样退出。
\$inner = '[Console]::OutputEncoding=[Text.Encoding]::UTF8; \$env:PYTHONUTF8=1; \$env:PYTHONIOENCODING="utf-8"; & "' + \$py + '" ${PY1_PY_WIN} $ARGS *>&1 | Out-File -FilePath ${PY1_OUT_WIN} -Encoding utf8; Add-Content -LiteralPath ${PY1_OUT_WIN} -Value ("[winrun-rc] " + \$LASTEXITCODE) -Encoding utf8'
\$b64 = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes(\$inner))
\$act = New-ScheduledTaskAction -Execute \$pwshExe -Argument ("-WindowStyle Hidden -NoProfile -ExecutionPolicy Bypass -EncodedCommand " + \$b64)
\$pri = New-ScheduledTaskPrincipal -UserId "administrator" -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName "${PY1_TASK}" -Action \$act -Principal \$pri -Force | Out-Null
Start-ScheduledTask -TaskName "${PY1_TASK}"
# 等它跑完：任务状态回到 Ready 就算结束，最多等 5 分钟。
for (\$i = 0; \$i -lt 150; \$i++) {
  Start-Sleep -Milliseconds 2000
  if ((Get-ScheduledTask -TaskName "${PY1_TASK}").State -ne "Running") { break }
}
Unregister-ScheduledTask -TaskName "${PY1_TASK}" -Confirm:\$false -ErrorAction SilentlyContinue
PS1EOF
  } > "$LOCAL_PS1"
  scp -q "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$LOCAL_PS1" "${USER_AT}:$(tr '\\' '/' <<<"$PY1_PS1_WIN")" \
    || { echo "winrun1: 送不上去 ps1（scp 失败）" >&2; exit 3; }
  # 严格走 pwsh 7（零 5.1 回退）。这一步的退出码和报错留着：没有 pwsh 7（127）、连不上，都要说出来。
  PY1_RC=0
  ssh "${SSH_OPTS[@]}" -o ConnectTimeout=330 "$USER_AT" \
    "if exist \"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" (\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -ExecutionPolicy Bypass -File ${PY1_PS1_WIN}) else (echo WINRUN_NO_PWSH7 >&2 & exit /b 127)" \
    >/dev/null 2>"$PY1_ERR" || PY1_RC=$?
  if ! scp -q "${SSH_OPTS[@]}" -o ConnectTimeout=30 "${USER_AT}:$(tr '\\' '/' <<<"$PY1_OUT_WIN")" "$TMP" 2>/dev/null; then
    echo "winrun1: 远端没有产生输出文件（计划任务可能没跑起来；ssh rc=${PY1_RC}）" >&2
    [ -s "$PY1_ERR" ] && tail -3 "$PY1_ERR" | sed 's/^/  /' >&2
    exit 4
  fi
  ssh "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$USER_AT" "del /Q ${PY1_PY_WIN} ${PY1_PS1_WIN} ${PY1_OUT_WIN}" >/dev/null 2>&1 \
    || echo "winrun1: 远端这次的 winrun-${RUN_ID}.* 没删掉（十分钟后 --py 会顺手清）" >&2
  if [ -n "$PY1_GUARD_PS" ] && grep -q 'WINPS_REFUSED: ' "$TMP"; then
    busy=$(sed -n 's/.*WINPS_REFUSED: //p' "$TMP" | tr -d '\r' | head -1)
    echo "winrun1: 拒绝关机——${busy}。请先处理完当前任务或故障。" >&2
    exit 5
  fi
  RC=$(sed -n 's/^\[winrun-rc\] //p' "$TMP" | tail -1 | tr -d '\r')
  { grep -v '^\[winrun-rc\] ' "$TMP" || true; } > "$TMP.clean"
  mv "$TMP.clean" "$TMP"
  if [ ! -s "$TMP" ]; then
    # 和 --py 同样的道理：空输出不是成功。--py1 走计划任务，最常见的原因是
    # 交互会话不存在（没登录）或任务被策略拦下。
    echo "winrun1: 脚本没有任何输出（0 字节）。检查是否有交互桌面会话在。" >&2
    exit 5
  fi
  "$MAC_PY" -c "$STRIP" "$TMP"
  case "$RC" in
    0) exit 0 ;;
    '') echo "winrun1: 远端脚本没有报出退出码——多半是 5 分钟到了被打断，或进程被杀" >&2; exit 1 ;;
    *[!0-9]*) echo "winrun1: 远端退出码读不懂（${RC}）" >&2; exit 1 ;;
    *) echo "winrun1: 远端脚本以退出码 ${RC} 结束（上面是它的输出）" >&2
       [ "$RC" -ge 1 ] && [ "$RC" -le 255 ] && exit "$RC"; exit 1 ;;
  esac
fi

if [ "${1:-}" = "--py" ]; then
  # Every failure here speaks. A script killed by the timeout can leave its remote python holding
  # winrun.out (0 bytes on every later call), so this branch cleans up first, as --py1 does.
  LOCAL_PY="${2:?用法: winrun.sh --py <本地 .py 文件> [参数...]}"
  [ -f "$LOCAL_PY" ] || { echo "找不到 $LOCAL_PY" >&2; exit 1; }
  shift 2
  # 每次调用用**唯一的**文件名。共用 winrun.out 那版栽过：上一轮的僵尸
  # （cmd.exe 攥着重定向 + python 还在跑）会把文件锁住，之后每一次调用都
  # 拿到 0 字节，而真正的原因在几百行日志之外。名字唯一了就锁不到下一次。
  # 两道发送前闸门放在**碰网络之前**：它们判的是脚本内容，跟机器无关，
  # 排在清理残留后面等于要先连一次机器才轮到它们——慢，而且
  # guardcheck.sh（闸门自检，2026-11-17 已删）想离线验证「闸门还活着」时会被网络失败挡在前面。
  # 2026-08-27 闸门自检就是这么发现这个顺序问题的。
  preflight_scan_check "$LOCAL_PY" || exit 2
  preflight_timefilter_check "$LOCAL_PY" || exit 2
  PY_IS_SHUTDOWN=0
  if [ -f "$ARK_SG_LIB" ]; then
    _sg_rc=0
    ark_sg_preflight py "winrun --py" "$USER_AT" "" "" "$LOCAL_PY" "$*" || _sg_rc=$?
    { [ "$_sg_rc" = 0 ] || [ "$_sg_rc" = 10 ]; } || exit 5
    [ "$_sg_rc" = 10 ] && PY_IS_SHUTDOWN=1
  fi

  # 只验闸门、不真发。guardcheck.sh（2026-11-17 已删）里那条「正常深路径不许被误杀」原来会
  # 真的去 SSH 一个不存在的测试地址（203.0.113.1），一直卡到连接超时——
  # 2026-08-31 实测：整个闸门自检 62 秒，其中 60 秒就耗在这一步等超时上，
  # 而它要验的东西（闸门放不放行）在碰网络之前就已经有答案了。
  if [ -n "${WINRUN_DRY_RUN:-}" ]; then
    echo "winrun: 闸门放行（dry-run，未发送）"
    exit 0
  fi

  RUN_ID="$$-$(date +%s)"
  REMOTE_PY="C:/ProgramData/winrun-run-${RUN_ID}.py"
  REMOTE_GUARD="C:/ProgramData/winrun-guard-${RUN_ID}.py"
  REMOTE_OUT="C:/ProgramData/winrun-${RUN_ID}.out"
  TMP="$(mktemp)"
  STAGE=""
  trap 'rm -f "$TMP" "$TMP.guard" "$TMP.err"; [ -z "$STAGE" ] || rm -rf "$STAGE"' EXIT

  # ① 上一轮的残留由**看门狗自己顺手收**（见下面 guard 里那几行），不再单开一次 pwsh。
  #
  #    原来这里要跑一段 PowerShell：杀掉还占着 winrun.out 的旧 python，再删旧输出。
  #    那是**唯一文件名之前**的事——那时候所有运行都写同一个 winrun.out，
  #    上一轮的僵尸会让这一轮拿到空文件或陈旧内容。现在每次运行的三个文件名都带
  #    唯一 id，抢不了，也读不串。而这一段每次要付一个 pwsh 冷启动：
  #    2026-09-08 实测 2.6 秒，占整趟 winrun 的五分之一，为的是防一个不存在的隐患。
  #
  #    僵尸进程本身不用管：看门狗到点会 os._exit 自己打死自己。

  # 要送的文件先在本地摆好，最后**一次传完**。2026-09-08 量的：跨境每次 scp
  # 约 1.5 秒，而这条路原来要 scp 四五次（脚本、看门狗、arklog、被 import 的模块），
  # 一次空跑就是 8 秒。这是我一天里用得最多的一条路，省下来的是我的每一次排查。
  STAGE="$(mktemp -d)"
  cp "$LOCAL_PY" "$STAGE/$(basename "${REMOTE_PY}")"

  # 远端看门狗：脚本自己超时就把自己打死，不用等本地那层。
  # 只有本地 ssh 超时的话，远端进程会继续跑并占住 winrun.out——正是上面
  # 「清上一轮残留」要处理的那个僵尸。两头都设上限，才是真的有上限。
  cat > "$TMP.guard" <<GUARD
import os, runpy, sys, threading, time
sys.path.insert(0, r"C:\ProgramData")      # 让脚本能 import arklog
# 机器的钟打在第一行：我在东京、机器在北京，差一小时。
# 手打时刻窗口时若抄了手机（东京）上的时间，这行就在同屏打脸。
print("[机器时间] " + time.strftime("%m-%d %H:%M:%S"), flush=True)
# 顺手收掉十分钟前的残留（原来这一步单开一次 pwsh，光冷启动就 2.6 秒）。
import glob
_now = time.time()
for _p in glob.glob(r"C:\ProgramData\winrun-*"):
    try:
        if _now - os.path.getmtime(_p) > 600:
            os.remove(_p)
    except OSError:
        pass
LIMIT = ${WINRUN_TIMEOUT}
def _bail():
    print("\n[winrun] 远端脚本超过 %d 秒硬上限，已强制中止。" % LIMIT, flush=True)
    print("[winrun] 需要更久就加 --timeout <秒数>，但先想清楚为什么这么久。", flush=True)
    os._exit(124)
t = threading.Timer(LIMIT, _bail); t.daemon = True; t.start()
sys.argv = ["winrun-run.py"] + sys.argv[1:]
# 退出码由**看门狗自己打进输出**，不靠 cmd 传。
# 2026-09-08 踩的坑：cmd 里「if errorlevel 1 (A) else (B) 与 C」这种写法，
# 后面那个 C 会被算进 else 分支——脚本一失败就走 if 分支，取输出那一步整个被跳过，
# 表现是「远端没有产生输出」，而其实脚本跑了、还打了东西。
# 注意这段在 heredoc 里且分隔符没加引号，所以**不许出现反引号**：
# bash 会把反引号当命令替换执行掉，把看门狗写坏（刚刚就这么栽了一次）。
_rc = 0
try:
GUARD
  if [ "$PY_IS_SHUTDOWN" = 1 ] && [ -z "${ARK_SHUTDOWN_OVERRIDE:-}" ]; then
    cat >> "$TMP.guard" <<'PYGUARD'
    import datetime as _dt, json as _json
    _busy_want = {"maa.exe", "maaend.exe", "endfield.exe", "ok-ww.exe", "client-win64-shipping.exe", "dnplayer.exe"}
    def _guard_list_names():
        try:
            import psutil as _psutil
        except ImportError:
            _psutil = None
        if _psutil is not None:
            _out = []
            for _p in _psutil.process_iter(attrs=("name",)):
                try:
                    _nm = str((_p.info or {}).get("name") or "")
                    if _nm:
                        _out.append(_nm)
                except (_psutil.NoSuchProcess, _psutil.ZombieProcess):
                    continue
            return _out
        if os.name != "nt":
            return None
        import ctypes as _ct
        from ctypes import wintypes as _wt
        class _PE32W(_ct.Structure):
            _fields_ = [
                ("dwSize", _wt.DWORD),
                ("cntUsage", _wt.DWORD),
                ("th32ProcessID", _wt.DWORD),
                ("th32DefaultHeapID", _ct.c_void_p),
                ("th32ModuleID", _wt.DWORD),
                ("cntThreads", _wt.DWORD),
                ("th32ParentProcessID", _wt.DWORD),
                ("pcPriClassBase", _ct.c_long),
                ("dwFlags", _wt.DWORD),
                ("szExeFile", _wt.WCHAR * 260),
            ]
        _k32 = _ct.windll.kernel32
        _k32.CreateToolhelp32Snapshot.argtypes = [_wt.DWORD, _wt.DWORD]
        _k32.CreateToolhelp32Snapshot.restype = _wt.HANDLE
        _k32.Process32FirstW.argtypes = [_wt.HANDLE, _ct.c_void_p]
        _k32.Process32FirstW.restype = _wt.BOOL
        _k32.Process32NextW.argtypes = [_wt.HANDLE, _ct.c_void_p]
        _k32.Process32NextW.restype = _wt.BOOL
        _k32.CloseHandle.argtypes = [_wt.HANDLE]
        _k32.CloseHandle.restype = _wt.BOOL
        _snap = _k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not _snap or _snap == _wt.HANDLE(-1).value:
            return None
        _names = []
        try:
            _pe = _PE32W()
            _pe.dwSize = _ct.sizeof(_pe)
            if not _k32.Process32FirstW(_snap, _ct.byref(_pe)):
                return None
            while True:
                if _pe.szExeFile:
                    _names.append(str(_pe.szExeFile))
                if not _k32.Process32NextW(_snap, _ct.byref(_pe)):
                    break
        finally:
            _k32.CloseHandle(_snap)
        return _names
    _refuse = ""
    try:
        _all_names = _guard_list_names()
        if not _all_names:
            _refuse = "进程表不可读（fail-closed 按有游戏在跑禁止关机）"
        else:
            _hits = sorted({_nm for _nm in _all_names if _nm.lower() in _busy_want})
            if _hits:
                _refuse = "任务在跑: " + ", ".join(_hits)
            else:
                # 故障留机锁只在中继的状态库 state.db 里（唯一真源），只读打开查 modes.alarm_hold
                _db = r"C:\ProgramData\ark-relay\state\state.db"
                if os.path.exists(_db):
                    import pathlib as _pl, sqlite3 as _sq
                    _con = _sq.connect(_pl.Path(_db).as_uri() + "?mode=ro", uri=True, timeout=5)
                    try:
                        _row = _con.execute("SELECT value FROM kv WHERE section=? AND key=?",
                                            ("modes", "alarm_hold")).fetchone()
                    finally:
                        _con.close()
                    _ah = _json.loads(_row[0]) if _row else None
                    if _ah is not None:
                        if not isinstance(_ah, dict) or not str(_ah.get("until") or "").strip():
                            _refuse = "故障留机锁状态损坏(缺少 until)"
                        else:
                            _u = _dt.datetime.fromisoformat(str(_ah["until"]).strip())
                            _bj = _dt.timezone(_dt.timedelta(hours=8))
                            _u = _u.replace(tzinfo=_bj) if _u.tzinfo is None else _u.astimezone(_bj)
                            if _dt.datetime.now(_bj) < _u:
                                _why = str(_ah.get("reason") or "有未修完的故障报警")
                                _refuse = f"故障留机锁生效至 {_u.strftime('%Y-%m-%d %H:%M')} ({_why})"
    except Exception as _gexc:
        _refuse = f"关机前检查失败（按有游戏在跑或状态异常禁止关机）: {type(_gexc).__name__}: {_gexc}"
    if _refuse:
        print("WINPS_REFUSED: " + _refuse, flush=True)
        _rc = 5
    else:
        runpy.run_path(
PYGUARD
    printf '            r"%s", run_name="__main__")\n' "${REMOTE_PY//\//\\}" >> "$TMP.guard"
  else
    printf '    runpy.run_path(r"%s", run_name="__main__")\n' "${REMOTE_PY//\//\\}" >> "$TMP.guard"
  fi
  cat >> "$TMP.guard" <<'GUARDTAIL'
except SystemExit as _e:
    _rc = _e.code if isinstance(_e.code, int) else (0 if _e.code is None else 1)
except BaseException:
    import traceback
    traceback.print_exc()
    _rc = 1
print("[winrun-rc] %d" % _rc, flush=True)
GUARDTAIL
  # 顺手送上 arklog.py：读日志的三个坑（时钟、字典序、格式）都在里面堵掉了，
  # 临时脚本 `from arklog import since` 就能用，不用每次自己拼过滤。
  if [ -f "$(dirname "${BASH_SOURCE[0]}")/lib/arklog.py" ]; then
    cp "$(dirname "${BASH_SOURCE[0]}")/lib/arklog.py" "$STAGE/arklog.py"
    # 顺带把被送的脚本 import 到的同目录模块也送过去。
    # 2026-08-28：maaend_task.py import maaend_essence，只送单文件 → 远端
    # ModuleNotFoundError。逐个特判会一直漏，所以按 import 语句自动带。
    for _m in $(grep -oE '^(from|import) +[a-z_][a-z0-9_]*' "$LOCAL_PY" 2>/dev/null \
                | awk '{print $2}' | sort -u); do
      _f="$(dirname "${BASH_SOURCE[0]}")/lib/${_m}.py"
      if [ -f "$_f" ] && [ "$_m" != "arklog" ]; then
        cp "$_f" "$STAGE/${_m}.py"
      fi
    done
  fi

  cp "$TMP.guard" "$STAGE/$(basename "${REMOTE_GUARD}")"
  rm -f "$TMP.guard"
  # 一条流推完。COPYFILE_DISABLE + --no-mac-metadata：不然 Mac 会把扩展属性
  # 打成 `._xxx` 一起送过去，在机器上撒一地垃圾（2026-09-08 部署那边刚踩过）。

  # ② 跑，并且**在同一次 ssh 里把结果带回来**。
  #
  #    输出仍然先写成机器上的 UTF-8 文件（中文不经过 936 控制台），但取回来不再另开
  #    一次 scp——scp 要单独谈一条 SFTP 通道，2026-09-08 实测那一步要 6 秒，
  #    占整趟 winrun 的将近一半。改成同一条命令里跑完就 base64 打到 stdout：
  #    base64 是纯 ASCII，照样绕开 936；顺手把三个临时文件删掉，省下第三次往返。
  #
  #    exit code 用**自己打的暗号**传回来，不用 ssh 的退出码：ssh 的退出码这里同时
  #    背着「远端 python 非零退出」和「连接本身失败」两件事，分不开。
  #    本地这层也加上限：ssh 自己不会因为远端卡住而返回。
  REMOTE_BOOT="C:/ProgramData/winrun-boot-${RUN_ID}.cmd"
  # 随同 tar 流下发一次性启动包装器：优先游戏机现役无版本号 ArkRelay 运行环境 Python，
  # 不存在时动态通过 pwsh 7 查注册表最高 semver Python（零硬编码 Python3xx，零额外往返）。
  cat > "$STAGE/$(basename "${REMOTE_BOOT}")" <<BOOTEOF
@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "ARK_WIN_PY=C:\Program Files\ArkRelay\runtime\python\python.exe"
if not exist "%ARK_WIN_PY%" (
  for /f "usebackq delims=" %%P in (\`"C:\Program Files\PowerShell\7\pwsh.exe" -NoProfile -Command "(Get-ChildItem 'HKLM:\SOFTWARE\Python\PythonCore\*\InstallPath' -EA SilentlyContinue | ForEach-Object { \$p=(Get-ItemProperty \$_.PSPath -EA SilentlyContinue).ExecutablePath; if (\$p -and (Test-Path -LiteralPath \$p)) { try { [pscustomobject]@{v=[version]((Split-Path (Split-Path \$_.PSPath -Parent) -Leaf) -replace '[^0-9.].*$',''); p=\$p} } catch {} } } | Sort-Object v -Descending | Select-Object -First 1 -ExpandProperty p)"\`) do set "ARK_WIN_PY=%%P"
)
if not exist "%ARK_WIN_PY%" (
  echo WINRUN_NO_PYTHON >&2
  exit /b 127
)
"%ARK_WIN_PY%" ${REMOTE_GUARD//\//\\} %* > ${REMOTE_OUT//\//\\} 2>&1
"%ARK_WIN_PY%" -c "import base64,sys;sys.stdout.write('WINRUN_B64='+base64.b64encode(open(r'${REMOTE_OUT//\//\\}','rb').read()).decode())"
del /Q ${REMOTE_PY//\//\\} ${REMOTE_GUARD//\//\\} ${REMOTE_OUT//\//\\} 2>nul
BOOTEOF
  # 注意：不能在 .cmd 内部删除自身（cmd 读下一行会报找不到批处理文件并返回非零），改为 call 返回后再删
  RUN_CMD="call ${REMOTE_BOOT//\//\\} $* & del /Q ${REMOTE_BOOT//\//\\} 2>nul"
  # 送文件和跑脚本合成**一次** ssh：`tar xzf -` 先把这一趟要用的文件解出来，
  # `&&` 保证解包成功才跑（解包失败就没有任何暗号回来，走下面的「没有输出」那条路）。
  # 2026-09-08 实测：分成两次是 4.8 秒，合并成一次 2.6 秒——跨境每一次往返都是钱。
  # `|| PIPE_RC=$?`：under set -e a failed ssh/tar used to end the script right here, before the
  # message below and the STAGE cleanup (Gemini B 12-05 P0-4). Its stderr is kept for that message.
  PIPE_RC=0
  RAW=$( (cd "$STAGE" && COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - .) \
        | ssh "${SSH_OPTS[@]}" -o ConnectTimeout=30 -o ServerAliveInterval=15 \
          -o ServerAliveCountMax=$(( WINRUN_TIMEOUT / 15 + 4 )) "$USER_AT" \
          "tar xzf - -C C:/ProgramData && $RUN_CMD" 2>"$TMP.err" | tr -d '\r') || PIPE_RC=$?
  rm -rf "$STAGE"
  B64=$(sed -n 's/^WINRUN_B64=//p' <<<"$RAW")
  if [ -z "$B64" ]; then
    echo "winrun: 远端没有产生输出（脚本可能根本没跑起来，或机器不可达；管道 rc=${PIPE_RC}）" >&2
    [ -s "$TMP.err" ] && tail -3 "$TMP.err" | tr -d '\r' | sed 's/^/  /' >&2
    exit 4
  fi
  printf '%s' "$B64" | base64 -d > "$TMP" 2>/dev/null || {
    echo "winrun: 输出解码失败，远端可能中途被打断" >&2; exit 4; }
  # 看门狗在正文最后一行报了退出码；取出来再把那一行抹掉，别让它出现在结果里。
  # `tr -d '\r'` 不能省：Windows 写出来的是 CRLF，取到的退出码其实是 "0\r"，
  # 和 "0" 一比就不相等，于是每次都误报「非零退出」。而调试打印时那个回车会把
  # 光标拉回行首，屏幕上看起来正好是 RC=[0]——2026-09-08 我盯着它找了半天。
  RC=$(sed -n 's/^\[winrun-rc\] //p' "$TMP" | tail -1 | tr -d '\r')
  SSH_FAILED=0
  [ -n "$RC" ] && [ "$RC" != "0" ] && SSH_FAILED=1
  if [ -z "$RC" ]; then
    echo "winrun: 远端脚本没有报出退出码——它多半是被硬中止了（超时或进程被杀）" >&2
    SSH_FAILED=1
  fi
  grep -v '^\[winrun-rc\] ' "$TMP" > "$TMP.clean" && mv "$TMP.clean" "$TMP"

  # ④ 空输出**不再当成成功**。这正是 826 那天骗过我的那一步。
  if [ ! -s "$TMP" ]; then
    echo "winrun: 脚本没有任何输出（0 字节）。可能是脚本本身没 print，" >&2
    echo "        也可能是远端 python 被杀/卡住。这不是成功，请当失败处理。" >&2
    exit 5
  fi
  if [ "$PY_IS_SHUTDOWN" = 1 ] && grep -q 'WINPS_REFUSED: ' "$TMP"; then
    busy=$(sed -n 's/.*WINPS_REFUSED: //p' "$TMP" | tr -d '\r' | head -1)
    echo "winrun: 拒绝关机——${busy}。请先处理完当前任务或故障。" >&2
    exit 5
  fi
  "$MAC_PY" -c "$STRIP" "$TMP"
  # The remote's exit code has to come out as it is. This used to `exit 0`
  # unconditionally and only drop a line on stderr, so the 「拒绝派发必须非零退出」
  # added to dispatch_guard on 2026-09-08 had no effect at all on run-one.sh, the
  # only path that actually calls it: a refused dispatch and a successful one gave
  # the caller the same code. okww_effective.py's `return 1` and emu-start.py's
  # SystemExit(2) were flattened the same way. Out of 1..255, or not a number: 1.
  if [ "$SSH_FAILED" = 1 ]; then
    echo "winrun: 远端命令以非零退出结束（上面是它的输出）" >&2
    case "$RC" in
      ''|*[!0-9]*) exit 1 ;;
      *) [ "$RC" -ge 1 ] && [ "$RC" -le 255 ] && exit "$RC" || exit 1 ;;
    esac
  fi
  exit 0
fi

MODE="cmd"
if [ "${1:-}" = "--ps" ]; then MODE="ps"; shift; fi
CMD="${1:?用法: winrun.sh [--ps|--get] '<命令或路径>'}"

# 每次调用用唯一的远端文件名（同 --py）：共用 winrun.ps1 / winrun.out 时，两个会话同时调用会
# 互相覆盖；上一轮的僵尸攥着 winrun.out 时旧文件既删不掉、新结果也写不进，读回来的就是上一轮的输出。
# 名字唯一了，不用先删旧文件，也读不到别人的结果；十分钟前的残留由 --py 的看门狗顺手收掉（winrun-*）。
RUN_ID="cmd-$$-$(date +%s)"
REMOTE_PS="C:/ProgramData/winrun-${RUN_ID}.ps1"
REMOTE_OUT="C:/ProgramData/winrun-${RUN_ID}.out"
REMOTE_OUT_WIN="C:\ProgramData\winrun-${RUN_ID}.out"
CMD_GUARD_PS=""
if [ -f "$ARK_SG_LIB" ]; then
  _sg_rc=0
  ark_sg_preflight "$MODE" "winrun" "$USER_AT" "$BUSY_NAMES" "$REMOTE_OUT_WIN" "$CMD" || _sg_rc=$?
  { [ "$_sg_rc" = 0 ] || [ "$_sg_rc" = 10 ]; } || exit 5
  [ "$_sg_rc" = 10 ] && CMD_GUARD_PS="$ARK_SG_SNIPPET"
fi

LOCAL_PS="$(mktemp)"
{
  # Windows PowerShell 5.1 reads a .ps1 as ANSI unless it opens with a
  # UTF-8 BOM. Without these three bytes, Chinese inside the script -
  # including in the command being run - is decoded as GBK and destroyed
  # before it executes.
  printf '\xef\xbb\xbf'
  echo '$ErrorActionPreference = "Continue"'
  echo '$ProgressPreference = "SilentlyContinue"'
  if [ -n "$CMD_GUARD_PS" ]; then
    printf '%s\n' "$CMD_GUARD_PS"
  fi
  if [ "$MODE" = ps ]; then
    # A child process that writes UTF-8 (python with PYTHONUTF8, curl, git) is
    # decoded by whatever [Console]::OutputEncoding says. Pin it to UTF-8 so
    # their output survives capture; without this the bytes are read as GBK.
    echo '[Console]::OutputEncoding = [Text.Encoding]::UTF8'
    echo '$OutputEncoding = [Text.Encoding]::UTF8'
    echo '$env:PYTHONUTF8 = "1"'
    echo '$env:PYTHONIOENCODING = "utf-8"'
    # 命令自己的成败（同 pwsh -Command 的规矩）：最后一句成功 → 0；最后一句失败 → 它的退出码
    # （原生程序）或 1；抛异常 → 1。写在输出末行 [winrun-rc] N，本地取出来原样退出。
    echo '$global:LASTEXITCODE = 0; $global:__wok = $true; $global:__wthrew = $false'
    printf '$out = & { try {\n%s\n$global:__wok = $? } catch { $_ | Out-String; $global:__wthrew = $true } } 2>&1 | Out-String\n' "$CMD"
    echo '$rc = if ($__wthrew) { 1 } elseif ($__wok) { 0 } elseif ($LASTEXITCODE) { $LASTEXITCODE } else { 1 }'
  else
    # chcp 65001 first: cmd's default codepage here is 936, so a UTF-8
    # command line reaches it as mojibake before it ever runs.
    echo '$enc = [Console]::OutputEncoding'
    echo '[Console]::OutputEncoding = [Text.Encoding]::UTF8'
    # 命令原样放进单引号 here-string：PowerShell 不再展开里面的 $ 和 `，" 也不会提前截断字符串。
    printf "\$__cmd = @'\n%s\n'@\n" "$CMD"
    echo '$out = & cmd /c "chcp 65001 >nul & $__cmd" 2>&1 | Out-String'
    echo '$rc = $LASTEXITCODE'
    echo '[Console]::OutputEncoding = $enc'
  fi
  echo 'if ($out -and -not $out.EndsWith("`n")) { $out += "`n" }'
  echo '$out += "[winrun-rc] $rc`n"'
  printf '[IO.File]::WriteAllText("%s", $out, (New-Object Text.UTF8Encoding($false)))\n' "$REMOTE_OUT_WIN"
} > "$LOCAL_PS"

TMP="$(mktemp)"
RUN_ERR="$(mktemp)"
trap 'rm -f "$TMP" "$LOCAL_PS" "$RUN_ERR"' EXIT
scp -q "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$LOCAL_PS" "${USER_AT}:${REMOTE_PS}" \
  || { echo "winrun: 脚本送不上机（scp 失败，上面是它的报错）" >&2; exit 3; }
# 严格使用 PowerShell 7（pwsh.exe），找不到直接 fail-closed 报错退出，零 5.1 回退。
# 远端命令自己的成败写在输出文件里；这一步的退出码和报错留着，输出文件取不回时一起报出来。
RUN_RC=0
ssh "${SSH_OPTS[@]}" -o ConnectTimeout=90 "$USER_AT" \
  "if exist \"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" (\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -ExecutionPolicy Bypass -File ${REMOTE_PS//\//\\}) else (echo WINRUN_NO_PWSH7 >&2 & exit /b 127)" \
  >/dev/null 2>"$RUN_ERR" || RUN_RC=$?
# 取不回输出文件是硬错误：说明脚本压根没跑（机器不可达 / pwsh 没起来），
# 而不是「这条命令没有输出」。这两件事必须分开报，混在一起就是静默失败。
if ! scp -q "${SSH_OPTS[@]}" -o ConnectTimeout=30 "${USER_AT}:${REMOTE_OUT}" "$TMP" 2>/dev/null; then
  echo "winrun: 远端没有产生 ${REMOTE_OUT##*/}（命令没跑起来，或机器不可达；ssh rc=${RUN_RC}）" >&2
  [ -s "$RUN_ERR" ] && sed 's/^/  /' "$RUN_ERR" >&2
  exit 4
fi
# 用完即删；删不掉要说出来（不影响这次结果：名字唯一，下一次读不到它）
ssh "${SSH_OPTS[@]}" -o ConnectTimeout=30 "$USER_AT" "del /Q ${REMOTE_PS//\//\\} ${REMOTE_OUT_WIN}" >/dev/null 2>&1 \
  || echo "winrun: 远端这次的 ${REMOTE_PS##*/} / ${REMOTE_OUT##*/} 没删掉（十分钟后 --py 会顺手清）" >&2
# 末行 [winrun-rc] N 是远端命令自己的退出码；没有这一行说明包装脚本没跑完，按失败算。
RC=$(sed -n 's/^\[winrun-rc\] //p' "$TMP" | tail -1 | tr -d '\r')
{ grep -v '^\[winrun-rc\] ' "$TMP" || true; } > "$TMP.clean"
mv "$TMP.clean" "$TMP"
# 空输出在 cmd/ps 模式下可能是合法的（比如 Get-Process 没匹配到），
# 所以不当失败，但要在 stderr 说一声，免得又被当成「成功且无事发生」。
[ -s "$TMP" ] || echo "winrun: 命令执行了，但没有任何输出（可能正常，也可能是命令写错了）" >&2
if [ -n "$CMD_GUARD_PS" ] && grep -q 'WINPS_REFUSED: ' "$TMP"; then
  busy=$(sed -n 's/.*WINPS_REFUSED: //p' "$TMP" | tr -d '\r' | head -1)
  echo "winrun: 拒绝关机——${busy}。请先处理完当前任务或故障。" >&2
  exit 5
fi
"$MAC_PY" -c "$STRIP" "$TMP"
case "$RC" in
  0) exit 0 ;;
  '') echo "winrun: 远端没写出退出码（包装脚本没跑完），按失败算" >&2; exit 1 ;;
  *[!0-9]*) echo "winrun: 远端命令以 ${RC} 结束" >&2; exit 1 ;;
  *) echo "winrun: 远端命令以 ${RC} 结束" >&2
     if [ "$RC" -ge 1 ] && [ "$RC" -le 255 ]; then exit "$RC"; fi
     exit 1 ;;
esac
