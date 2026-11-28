"""游戏机地址与 AUTO-MAS 端口的唯一出处（Mac 侧 Python 脚本用）。

为什么要有这个文件：
  游戏机的 Tailscale 地址和 AUTO-MAS 后端端口原来在九个 Mac 脚本里各写一份，
  哪天地址一变就得九处一起改，漏一处那个脚本就连到旧地址上去。现在默认值只写在
  这里（Python）和同目录的 host_env.sh（bash）两处，两处的值由
  relay/tests/test_batch6_hardening.py 逐字核对一致。

取值规矩（和各脚本原来的写法一致）：
  - 环境变量 ARK_HOST 设了且不是空白，就用它；否则用 DEFAULT_GAME_HOST。
  - 环境变量 ARK_MAS_PORT 设了且是 1–65535 的整数，就用它；否则用 DEFAULT_MAS_PORT。
    写错的端口（字母、0、超范围）不会被原样拼进地址里，退回默认端口。
  - 每次调用都现读环境变量，测试或调用方中途改了环境变量立刻生效。

本文件只读环境变量，不联网、不起子进程，在 Mac 和游戏机上都能直接 import
（winrun.sh --py 会按 import 语句把同目录模块一起送上机）。
"""
from __future__ import annotations

import os

# 游戏机（ins）的 Tailscale 地址。
DEFAULT_GAME_HOST = "100.65.39.119"
# AUTO-MAS 后端的端口（2026-08-23 实测，重启不变）。
DEFAULT_MAS_PORT = 36163
# 只去 ASCII/POSIX 空白（空格、制表符、换行、回车等），与 host_env.sh 的 [![:space:]] 口径 100% 一致。
_ASCII_WS = " \t\n\r\v\f"


def game_host() -> str:
    """游戏机地址：ARK_HOST（去掉首尾空白后非空）优先，否则默认地址。"""
    raw = (os.environ.get("ARK_HOST") or "").strip(_ASCII_WS)
    return raw or DEFAULT_GAME_HOST


def mas_port() -> int:
    """AUTO-MAS 端口：ARK_MAS_PORT 是合法端口号就用它，否则默认端口。"""
    raw = (os.environ.get("ARK_MAS_PORT") or "").strip(_ASCII_WS)
    # 只认纯 ASCII 数字、最多 5 位（和 host_env.sh 同一口径）：int() 还会吃下
    # "+80"、"1_0"、全角数字，bash 那边不认，两边就会连到不同端口上去。
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 5):
        return DEFAULT_MAS_PORT
    port = int(raw)
    # 0 和超出 65535 的数拼进地址只会连不上，按写错处理。
    return port if 1 <= port <= 65535 else DEFAULT_MAS_PORT


def mas_base(host: str | None = None) -> str:
    """AUTO-MAS 后端的根地址，例如 http://100.65.39.119:36163。

    host 不给就用 game_host()；在游戏机本机上跑的脚本传 "127.0.0.1"。
    """
    return f"http://{host or game_host()}:{mas_port()}"
