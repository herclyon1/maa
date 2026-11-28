# shellcheck shell=bash
# 游戏机地址与 AUTO-MAS 端口的唯一出处（Mac 侧 bash 脚本用）。
#
# 用法（和 powercut-guard.sh 一样先看文件在不在：`.` 一个不存在的文件会让脚本直接退出，
# 单独拷走一份脚本时仍要能跑，所以各脚本在找不到本文件时保留原来的默认值）：
#   ARK_HOST_ENV_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/host_env.sh"
#   if [ -f "$ARK_HOST_ENV_LIB" ]; then
#     # shellcheck source=lib/host_env.sh
#     . "$ARK_HOST_ENV_LIB"
#   fi
#   HOST="${ARK_GAME_HOST:-${ARK_HOST:-100.65.39.119}}"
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

# 游戏机地址：空字符串和没设一样，都回落默认（与各脚本原来的 ${ARK_HOST:-默认} 一致）
ARK_GAME_HOST="${ARK_HOST:-$ARK_HOST_DEFAULT}"

# AUTO-MAS 端口：只认纯数字且在 1–65535 之间，写错了不拼进地址，回落默认端口
ARK_GAME_MAS_PORT="$ARK_MAS_PORT_DEFAULT"
case "${ARK_MAS_PORT:-}" in
  ''|*[!0-9]*) ;;
  *)
    # 10# 前缀：按十进制读，避免 0808 这类前导零被当成八进制报错
    if [ "${#ARK_MAS_PORT}" -le 5 ] && [ "$((10#$ARK_MAS_PORT))" -ge 1 ] && [ "$((10#$ARK_MAS_PORT))" -le 65535 ]; then
      ARK_GAME_MAS_PORT="$((10#$ARK_MAS_PORT))"
    fi
    ;;
esac
