#!/usr/bin/env bash
# 解析 Mac 上运行中继测试与工具的最新版 Python（零硬编码版本号，绝不回退 /usr/bin/python3）。
#
# 工作方式（严格遵循 ~/Money/tools/verify_latest_python.py 动态范式）：
#   1. 前置 /opt/homebrew/bin 到 PATH，入口固定为滚动无版本号 /opt/homebrew/bin/python3；
#   2. 运行时动态读取 /opt/homebrew/Cellar/python@* 最高已装版本，强制要求
#      called_ver == max_installed_ver（未来升级 3.15->3.16 / 3.18->3.19 零改码自动跟进）；
#   3. 在主仓库共享目录维护 .venv-relaytest（装齐 relay/requirements.txt 非 win32 依赖 + numpy），
#      当底层 Python 版本或依赖变化时自动重建，并校验虚拟环境实际版本与最新版完全一致。
set -euo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"

RELAY_BASE_PY="${RELAY_BASE_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$RELAY_BASE_PY" ]; then
  echo "relay-python: 找不到最新版 Python（${RELAY_BASE_PY}）；请用 brew install python 安装，严禁回退系统旧版" >&2
  exit 3
fi

# 动态比对 called_ver == max_installed_ver（按 major.minor.micro 三段完整语义版本比对，零硬编码任何版本号字符串）
BASE_VER="$("$RELAY_BASE_PY" -c 'import os, re, sys; from pathlib import Path
cur = (sys.version_info[0], sys.version_info[1], sys.version_info[2])
cellar = Path(os.environ.get("RELAY_HOMEBREW_CELLAR") or "/opt/homebrew/Cellar")
if cellar.is_dir():
    vers = []
    for p in cellar.glob("python@*"):
        if not p.is_dir():
            continue
        found_sub = False
        for vd in p.iterdir():
            if vd.is_dir():
                m3 = re.match(r"^(\d+)\.(\d+)\.(\d+)", vd.name)
                if m3:
                    vers.append((int(m3.group(1)), int(m3.group(2)), int(m3.group(3))))
                    found_sub = True
        if not found_sub:
            m2 = re.search(r"(\d+)\.(\d+)", p.name)
            if m2:
                vers.append((int(m2.group(1)), int(m2.group(2)), 0))
    if vers and cur != max(vers):
        top = max(vers)
        sys.stderr.write(f"relay-python: 调用版本 {cur[0]}.{cur[1]}.{cur[2]} != 本机 Homebrew 最高版本 {top[0]}.{top[1]}.{top[2]}\n")
        sys.exit(4)
print(f"{cur[0]}.{cur[1]}.{cur[2]}")')"

here=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
common=$(git -C "$here" rev-parse --path-format=absolute --git-common-dir)
venv="${RELAY_VENV:-$(dirname "$common")/.venv-relaytest}"
# numpy 仅供 relay/tests 图像测试夹具使用，非游戏机中继运行依赖
want="$(grep -vE '^\s*(#|$)' "$here/relay/requirements.txt" | grep -v 'sys_platform == "win32"' | sort | tr '\n' ' ')numpy|Python ${BASE_VER}"

if [ ! -x "$venv/bin/python" ] || [ "$(cat "$venv/.want" 2>/dev/null || true)" != "$want" ]; then
  command -v uv >/dev/null || { echo "relay-python: 缺少 uv（brew install uv）" >&2; exit 3; }
  # 多 worktree 同时跑 lint 时串行重建虚拟环境。锁是内核的 flock：持锁的进程不管怎么死（包括 kill -9），
  # 锁都随它的文件描述符一起放掉。原来是 mkdir 目录锁 + while sleep 1 死等：重建被杀掉一次，
  # 目录锁就永远留着，之后所有 lint / 部署都在这里无限卡住。等锁有上限，到点大声失败。
  # 锁文件和原来的目录锁不同名（$venv.lock 若是残留目录，open 不了它）。
  "$RELAY_BASE_PY" - "$venv.flock" "${RELAY_VENV_LOCK_WAIT_S:-900}" bash -c '
    set -euo pipefail
    venv="$1"; base_py="$2"; here="$3"; want="$4"
    if [ ! -x "$venv/bin/python" ] || [ "$(cat "$venv/.want" 2>/dev/null || true)" != "$want" ]; then
      uv venv -q --clear --python "$base_py" "$venv" >&2
      grep -vE "^\s*(#|$)" "$here/relay/requirements.txt" | grep -v "sys_platform == \"win32\"" \
        | uv pip install -q --python "$venv/bin/python" -r /dev/stdin numpy >&2
      printf "%s" "$want" > "$venv/.want"
    fi' _ "$venv" "$RELAY_BASE_PY" "$here" "$want" <<'PY'
import fcntl, os, signal, subprocess, sys
path, wait_raw, cmd = sys.argv[1], sys.argv[2], sys.argv[3:]
wait_s = float(wait_raw)
fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)


def _late(*_):
    sys.stderr.write(f"relay-python: 等了 {wait_raw} 秒还拿不到 {path}（别的进程正在重建虚拟环境、迟迟不完），不再等\n")
    os._exit(5)


signal.signal(signal.SIGALRM, _late)
signal.setitimer(signal.ITIMER_REAL, wait_s)
fcntl.flock(fd, fcntl.LOCK_EX)
signal.setitimer(signal.ITIMER_REAL, 0)
# 锁的描述符传给重建进程：只杀掉这个 Python 时，正在跑的 uv 仍攥着锁，别人不会同时重建同一个目录
sys.exit(subprocess.run(cmd, stdin=subprocess.DEVNULL, pass_fds=(fd,)).returncode)
PY
fi

# 二次核验：确保虚拟环境实际运行版本 == 本机最新版（防悬空旧软链）
VENV_VER="$("$venv/bin/python" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}")')"
if [ "$VENV_VER" != "$BASE_VER" ]; then
  echo "relay-python: 虚拟环境版本（${VENV_VER}）与本机最新版（${BASE_VER}）不一致，拒绝使用" >&2
  exit 4
fi
echo "$venv/bin/python"
