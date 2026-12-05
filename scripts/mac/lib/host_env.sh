# shellcheck shell=bash
# 游戏机地址与 AUTO-MAS 端口的唯一出处（Mac 侧 bash 脚本用）。
#
# 用法（游戏机地址只写在这里和 host_env.py；脚本找不到本文件就大声报错退出，绝不自带兜底地址）：
#   ARK_HOST_ENV_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/host_env.sh"
#   if [ ! -f "$ARK_HOST_ENV_LIB" ]; then
#     echo "xxx.sh: 找不到 ${ARK_HOST_ENV_LIB}（游戏机地址的唯一出处），不知道该连哪台机器" >&2
#     exit 1
#   fi
#   # shellcheck source=lib/host_env.sh
#   . "$ARK_HOST_ENV_LIB"
#   HOST="$ARK_GAME_HOST"
#
# 载入后得到两个变量（只设值，不 export，不改调用方的 ARK_HOST / ARK_MAS_PORT）：
#   ARK_GAME_HOST      游戏机地址：ARK_HOST 非空就用它，否则默认地址
#   ARK_GAME_MAS_PORT  AUTO-MAS 端口：ARK_MAS_PORT 是 1–65535 的整数就用它，否则默认端口
#
# 默认值和同目录 host_env.py 的 DEFAULT_GAME_HOST / DEFAULT_MAS_PORT 必须一模一样，
# relay/tests/test_batch6_hardening.py 会逐字核对，改一处必须两处一起改。
#
# 下面几个变量由载入本文件的脚本使用，本文件里自己不用，所以对 SC2034（变量没用到）放行。
# shellcheck disable=SC2034

ARK_HOST_DEFAULT="100.65.39.119"
ARK_MAS_PORT_DEFAULT="36163"

# 游戏机地址：去掉首尾 ASCII 空白（空格、制表符、换行、回车等）后非空就用它，否则回落默认地址
# （纯 bash 参数展开、不依赖 locale、不启子进程，兼容 macOS bash 3.2，与 host_env.py 100% 同一口径）
_ark_ws=$' \t\n\r\v\f'
_ark_h="${ARK_HOST:-}"
_ark_h="${_ark_h#"${_ark_h%%[!"$_ark_ws"]*}"}"
_ark_h="${_ark_h%"${_ark_h##*[!"$_ark_ws"]}"}"
ARK_GAME_HOST="${_ark_h:-$ARK_HOST_DEFAULT}"

# AUTO-MAS 端口：去掉首尾 ASCII 空白后只认纯 ASCII 数字且在 1–65535 之间，写错了不拼进地址，回落默认端口
ARK_GAME_MAS_PORT="$ARK_MAS_PORT_DEFAULT"
_ark_p="${ARK_MAS_PORT:-}"
_ark_p="${_ark_p#"${_ark_p%%[!"$_ark_ws"]*}"}"
_ark_p="${_ark_p%"${_ark_p##*[!"$_ark_ws"]}"}"
case "$_ark_p" in
  ''|*[!0123456789]*) ;;
  *)
    # 10# 前缀：按十进制读，避免 0808 这类前导零被当成八进制报错
    if [ "${#_ark_p}" -le 5 ] && [ "$((10#$_ark_p))" -ge 1 ] && [ "$((10#$_ark_p))" -le 65535 ]; then
      ARK_GAME_MAS_PORT="$((10#$_ark_p))"
    fi
    ;;
esac
unset _ark_ws _ark_h _ark_p
