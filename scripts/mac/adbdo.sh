#!/usr/bin/env bash
# 直接驱动游戏机上那台安卓模拟器（雷电里的明日方舟）。
#
# **为什么不用 winrun**：winrun 一次约 10 秒——scp 一个脚本过去、建一个计划
# 任务、再轮询产出文件。那一套是为了拿到**有桌面的交互会话**（见 memory
# relay-runs-in-session-0）。而 adb 是跟一个 TCP 端口说话，**不需要桌面**，
# 普通 ssh 就够。手动驱动游戏界面时一步一截图，一步 10 秒和一步 1 秒是
# 能不能干活的分界。2026-09-04 手动打保全时量的：winrun 9.9s，这里 1.1s。
#
# **为什么每次都先 connect**：LDPlayer 的 adb 连接会自己掉，掉了之后
# `adb devices` 是空的、`exec-out` 返回 0 字节、`dumpsys` 也空——看起来像
# 截图坏了，其实只是没连上。connect 是幂等的，白连一次不花钱。
#
# 用法：
#   adbdo.sh tap X Y                 点一下
#   adbdo.sh swipe X1 Y1 X2 Y2 [MS]  滑动
#   adbdo.sh key KEYCODE             按键（如 KEYCODE_BACK）
#   adbdo.sh shot [本地路径]          截图并取回（默认 ./shot.png）
#   adbdo.sh focus                   当前前台窗口
#   adbdo.sh raw <adb 参数...>        任意 adb 命令
#   adbdo.sh seq 'tap 100 200' 'sleep 2' 'tap 300 400' 'shot'
#                                    一次连发多步，**只走一趟 ssh**
set -euo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
# Every call leaves one line in ~/.cache/ark-relay/mac_actions.log (lib/mac-action-log.sh).
# (`.` of a missing file ends a bash script, so it is looked for first: a copy of this script
# alone, as the tests make, still runs.)
ARK_ACTION_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/mac-action-log.sh"
if [ -f "$ARK_ACTION_LIB" ]; then
  # shellcheck source=lib/mac-action-log.sh
  . "$ARK_ACTION_LIB"; ark_action_log ${1+"$@"}
fi

case "${1:-}" in
  tap|swipe|key|text|focus|shot|raw|seq)
    # 第 1 层断电硬锁（08:40:00–08:45:59 CST 禁止向游戏机发远程命令，返回 RC=78）
    ARK_PC_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/powercut-guard.sh"
    if [ -f "$ARK_PC_LIB" ]; then
      # shellcheck source=lib/powercut-guard.sh
      . "$ARK_PC_LIB"
      ark_powercut_guard 1 "adbdo.sh" || exit $?
    fi
    ;;
esac

# 游戏机地址只从 lib/host_env.sh 取（唯一出处）；找不到就大声报错退出，不猜地址
ARK_HOST_ENV_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/host_env.sh"
if [ ! -f "$ARK_HOST_ENV_LIB" ]; then
  echo "adbdo.sh: 找不到 ${ARK_HOST_ENV_LIB}（游戏机地址的唯一出处），不知道该连哪台机器" >&2
  exit 1
fi
# shellcheck source=lib/host_env.sh
. "$ARK_HOST_ENV_LIB"
HOST="$ARK_GAME_HOST"
USER_AT="Administrator@${HOST}"
# 连接复用交给 ~/.ssh/config 里的 `Host ins` 那一段（ControlMaster/ControlPath/
# ControlPersist 都在那儿）。**这里不许再自带 ControlPath**：自带等于另开一条主连接，
# 和别的脚本、和我在命令行随手敲的 ssh 各连各的。2026-09-08 实测：不共享每次握手
# 2.3 秒，共享之后 0.37 秒——跨境每个远程操作都要先付这笔钱，一天付几百次。
SSH_OPTS=(
          -o ConnectTimeout=20)
ADB='D:\LD-MRFZ\LDPlayer9\adb.exe'
DEV="127.0.0.1:7555"
REMOTE_PNG='C:\ProgramData\ark-shot.png'

# 复用通道偶尔会死（对面重启网络、笔记本睡醒）。表现是 "read from master
# failed: Broken pipe"，而且**这一条命令会挂到超时**。所以失败就把套接字扔掉
# 重来一次——第二次会自己重新建通道。2026-09-04 手动打保全时被卡过一次。
# 只有连接本身坏了（ssh 自己的 255）才重来：远端命令自己失败时重来，会把已经点成功的那几下再点一遍。
run() {
  local rc=0
  ssh "${SSH_OPTS[@]}" -o BatchMode=yes "$USER_AT" "$@" 2>/dev/null || rc=$?
  [ "$rc" = 255 ] || return "$rc"
  # `-O exit` 让 ssh 自己按配置里的 ControlPath 去关掉那条主连接，
  # 不用我们知道它在哪——路径现在归 ~/.ssh/config 管。
  ssh -O exit "$USER_AT" 2>/dev/null || true
  # shellcheck disable=SC2029  # 命令本来就要在 Mac 这边拼好再整段送到游戏机上跑
  ssh "${SSH_OPTS[@]}" "$USER_AT" "$@"
}

# 一条命令里先 connect 再干活，省一趟往返。
with_connect() { run "\"$ADB\" connect $DEV >nul 2>&1 & $*"; }

# 下面几处 tr '\\' '/' 是把 Windows 反斜杠路径换成 scp 认的正斜杠，不是想转义单引号
# shellcheck disable=SC1003
# 一次截图：先把手机上和游戏机上的旧图都删掉，再截、再拉，截不成或拉不成整条就失败。
# 原来是单 & 串起来：截图失败照样把上一张 /sdcard/ark.png 拉回来，当成新图交出去。
SHOT_STEPS="(del /f /q $REMOTE_PNG >nul 2>&1 & \"$ADB\" -s $DEV shell rm -f /sdcard/ark.png) \
 && \"$ADB\" -s $DEV shell screencap -p /sdcard/ark.png \
 && \"$ADB\" -s $DEV pull /sdcard/ark.png $REMOTE_PNG >nul 2>&1"

fetch_shot() {
  local dest="${1:-shot.png}" out
  out=$(with_connect "$SHOT_STEPS && echo SHOT_OK") || true
  case "$out" in
    *SHOT_OK*) ;;
    *) echo "adbdo: 截图没做成（截不了或拉不回游戏机），不交旧图" >&2; return 1 ;;
  esac
  scp -q "${SSH_OPTS[@]}" "${USER_AT}:$(printf '%s' "$REMOTE_PNG" | tr '\\' '/')" "$dest" \
    || { ssh -O exit "$USER_AT" 2>/dev/null || true; scp -q "${SSH_OPTS[@]}" \
         "${USER_AT}:$(printf '%s' "$REMOTE_PNG" | tr '\\' '/')" "$dest"; }
  printf '%s  %s 字节\n' "$dest" "$(wc -c < "$dest" | tr -d ' ')"
}

case "${1:-}" in
  tap)    shift; with_connect "\"$ADB\" -s $DEV shell input tap $1 $2" >/dev/null ;;
  swipe)  shift; with_connect "\"$ADB\" -s $DEV shell input swipe $1 $2 $3 $4 ${5:-400}" >/dev/null ;;
  key)    shift; with_connect "\"$ADB\" -s $DEV shell input keyevent $1" >/dev/null ;;
  text)   shift; with_connect "\"$ADB\" -s $DEV shell input text '$1'" >/dev/null ;;
  focus)  with_connect "\"$ADB\" -s $DEV shell dumpsys window | findstr mCurrentFocus" ;;
  shot)   shift; fetch_shot "${1:-shot.png}" ;;
  raw)    shift; with_connect "\"$ADB\" -s $DEV $*" ;;
  seq)
    # 一趟 ssh 里按顺序做完，最后如果有 shot 再单独取回图。
    # 每一步用 && 接上：哪一步失败，后面的不做，最后的 SEQ_DONE 也不出现，整条报错（原来单 & 一路吞到底，回 0）。
    shift
    cmd=""
    want_shot=""
    for step in "$@"; do
      # shellcheck disable=SC2086  # 故意按空格拆开：每一步是「动作 参数...」一整串
      set -- $step
      case "$1" in
        tap)   cmd+="\"$ADB\" -s $DEV shell input tap $2 $3 && " ;;
        swipe) cmd+="\"$ADB\" -s $DEV shell input swipe $2 $3 $4 $5 ${6:-400} && " ;;
        key)   cmd+="\"$ADB\" -s $DEV shell input keyevent $2 && " ;;
        sleep) cmd+="ping -n $(( $2 + 1 )) 127.0.0.1 >nul && " ;;
        shot)  cmd+="$SHOT_STEPS && "
               want_shot=1 ;;
        *) echo "seq 不认识这一步：$step" >&2; exit 2 ;;
      esac
    done
    seq_out=$(with_connect "(${cmd}echo SEQ_DONE)") || true
    case "$seq_out" in
      *SEQ_DONE*) ;;
      *) echo "adbdo: seq 中途有一步失败，后面的没做${want_shot:+（不取图，免得交出旧图）}" >&2; exit 1 ;;
    esac
    # 没有 shot 的 seq 到这里就做完了（原来这行 [ -n "" ] && … 的 1 成了整个脚本的退出码）
    if [ -n "$want_shot" ]; then
      # shellcheck disable=SC1003  # 同 fetch_shot：反斜杠换正斜杠
      scp -q "${SSH_OPTS[@]}" "${USER_AT}:$(printf '%s' "$REMOTE_PNG" | tr '\\' '/')" "${ARK_SHOT:-shot.png}" \
        || { echo "adbdo: seq 的截图取不回来" >&2; exit 1; }
      printf '%s  %s 字节\n' "${ARK_SHOT:-shot.png}" "$(wc -c < "${ARK_SHOT:-shot.png}" | tr -d ' ')"
    fi
    ;;
  *)
    sed -n '/^# 用法：/,/^set -euo/p' "$0" | sed '$d'
    exit 2 ;;
esac
