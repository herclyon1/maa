#!/usr/bin/env bash
# 仓库自检：只留 4 项，每项都挡过真出事的写法（2026-12-05 从 17 项砍到 4 项）。
#
#   scripts/mac/lint-repo.sh
#
# 1. 不许用 PowerShell 5.1 / wmic / /usr/bin/python3 / 硬编码旧版 Python
# 2. ssh 送 PowerShell 必须走 -EncodedCommand
# 3. 公开仓库里不许有他人身份、登录方式、账密
# 4. 最新版 Python 严格编译 + 几个核心单测（单进程一个接一个跑，不并发、不等后台）
set -uo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 1

RELAY_HOST_PY="${RELAY_HOST_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$RELAY_HOST_PY" ]; then
  echo "  ✗ 找不到最新版 Homebrew Python（${RELAY_HOST_PY}），拒绝退回系统旧版" >&2
  exit 1
fi

FAIL=0
note() { printf '  ✗ %s\n' "$1"; FAIL=1; }
ok()   { printf '  ✅ %s\n' "$1"; }
# 使用临时文件承接 Python 自检输出，兼容 macOS 自带 bash 3.2（避免在 $() 内嵌 heredoc 引号解析异常）
LINT_TMP="$(mktemp)"
trap 'rm -f "$LINT_TMP"' EXIT

# PowerShell 5.1 默认非 UTF-8 且已被用户永久禁用，wmic 在 Win11 25H2 不存在；
# 扫描覆盖 relay/ packaging/ scripts/（包含 .ps1），0 容忍拦截 5.1 / else (powershell / wmic /
# /usr/bin/python3 / 静态 Python 版本 floor 与旧版本号命名。
echo "▶ 1/4 不许用 PowerShell 5.1 / wmic / /usr/bin/python3 / 静态版本 floor / 硬编码旧版 Python 路径"
if "$RELAY_HOST_PY" - <<'PY' >"$LINT_TMP"
import re, sys
from pathlib import Path

ROOTS = ("relay", "packaging", "scripts")
SCAN_SUFFIXES = {".py", ".sh", ".ps1", ".bat", ".cmd", ".plist"}
SKIP_DIRS = {"__pycache__", "fixtures", "okww_files", ".git"}
SKIP_EXACT = {
    "scripts/mac/lint-repo.sh",
    "relay/tests/test_iron_rules_gate.py",
    "relay/tests/fx_samples.json",
}
# 按（文件, 规则标签, 行特征子串）精准豁免守卫脚本自身的规则定义/提示行，严禁整文件放行
GUARD_LINE_EXEMPTS = (
    ("scripts/mac/lib/shutdown_guard.py", "wmic调用", r"\bwmic(?:\.exe)?\b[^\r\n]*\bcall\s+(?:shutdown|reboot|Win32Shutdown)"),
    ("scripts/mac/lib/shutdown_guard.py", "wmic调用", r"(?:shutdown|logoff|cmd|pwsh|powershell|wmic|rundll32)(?:\.exe)?$"),
    ("scripts/mac/winps.sh", "wmic调用", r"grep -qE '\bssh\b|\bwmic\b'"),
    ("scripts/mac/winps.sh", "wmic调用", 'echo "winps: 脚本里出现了 ssh 或 wmic'),
    ("scripts/mac/winps.sh", "wmic调用", 'echo "       PowerShell 侧请用 Get-CimInstance 取代 wmic'),
    ("relay/tests/test_ops_gates.py", "系统旧版Python", 'sys_py = Path("/usr/bin/python3")'),
)

PATTERNS = [
    ("PS5.1可执行", re.compile(r"powershell\.exe", re.I)),
    ("PS5.1目录", re.compile(r"WindowsPowerShell[\\/]+v1\.0", re.I)),
    ("PS5.1兜底", re.compile(r"else\s*\(\s*powershell\b", re.I)),
    ("裸powershell调用", re.compile(r"""(?:['"]powershell['"]|\bpowershell\s+-(?:NoProfile|Command|EncodedCommand|ExecutionPolicy|File|WindowStyle|NonInteractive)\b)""", re.I)),
    ("wmic调用", re.compile(r"""(?:^|[\s'"\x60(;&|])wmic(?:\.exe)?(?=$|[\s'"\x60);&|])""", re.I)),
    ("系统旧版Python", re.compile(r"/usr/bin/python3\b")),
    ("静态Python版本floor", re.compile(r"""(?:["']Python\s+3\.\d+\.?["']\*|["']Python\s+3\.\d+\.\*["']|\bPython\\?\s+3\.\d+\.\*|\bsys\.version_info\s*(?:>=|<=|<|>|==|!=)\s*\(\s*3\s*,\s*\d+|\.startswith\(\s*\(?["']Python\s+3\.\d+)""")),
    ("旧版本号变量名", re.compile(r"\b(?:RELAY_)?PY3\d\d\b")),
    ("Windows硬编码Python3xx目录", re.compile(r"Program Files[\\/]+Python3\d\d", re.I)),
    ("旧3.12.0路径", re.compile(r"automas[\\/]+environment[\\/]+python[\\/]+python\.exe", re.I)),
]

def _is_line_exempt(rel: str, label: str, line: str) -> bool:
    for ex_rel, ex_label, marker in GUARD_LINE_EXEMPTS:
        if rel == ex_rel and label == ex_label and marker in line:
            return True
    return False

hits = []
for top in ROOTS:
    base = Path(top)
    if not base.exists():
        continue
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.suffix.lower() not in SCAN_SUFFIXES:
            continue
        rel = p.as_posix()
        if rel in SKIP_EXACT:
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for idx, line in enumerate(lines, 1):
            stripped = line.lstrip()
            # 跳过纯注释行（# 或 rem）
            if stripped.startswith("#") or re.match(r"(?i)^rem\b", stripped):
                continue
            for label, pat in PATTERNS:
                if pat.search(line):
                    # 按行特征表精准豁免守卫脚本的规则定义/提示行（绝不做整文件豁免）
                    if _is_line_exempt(rel, label, line):
                        continue
                    # 历史单测模拟命令行样本或中文测试标题打印（如 "没有 wmic 的机器"）不视作活跃调用
                    if rel.startswith("relay/tests/") and (
                        label == "Windows硬编码Python3xx目录"
                        or (label == "wmic调用" and stripped.startswith("print("))
                    ):
                        continue
                    hits.append(f"{rel}:{idx}: [{label}] {stripped[:120]}")
                    break

# Mac 脚本不许直接调裸 python3（非交互环境会静默落到系统旧版 3.9）
targets = sorted(Path("scripts/mac").glob("*.sh")) + sorted(Path("scripts/mac/lib").glob("*.sh"))
bare_re = re.compile(r"(?:^|[;&|(\s\x60=])python3(?:\s|$)")
for p in targets:
    if not p.is_file() or p.name == "lint-repo.sh":
        continue
    in_heredoc = None
    for idx, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        s = line.strip()
        if in_heredoc is not None:
            if s == in_heredoc:
                in_heredoc = None
            continue
        m_hd = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m_hd:
            in_heredoc = m_hd.group(1)
        if not s or s.startswith("#"):
            continue
        # 去掉双引号/单引号里的纯提示文字后再检测命令位置裸 python3
        code_part = re.sub(r'"[^"]*"|\'[^\']*\'', '""', line.split("#", 1)[0])
        if bare_re.search(code_part) and "/python3" not in code_part:
            hits.append(f"{p.as_posix()}:{idx}: [裸python3] {s[:120]}")

if hits:
    print("\n".join(hits))
    sys.exit(1)
PY
then
  ok "全仓 0 处 PowerShell 5.1 / wmic / /usr/bin/python3 / 静态版本 floor / PY3xx / Python3xx / 旧 3.12 路径 / 裸 python3"
else
  note "发现违禁旧工具或硬编码版本路径："
  head -12 "$LINT_TMP" | sed 's/^/       /'
fi

# bash、ssh、cmd 各剥一层引号；-EncodedCommand 走 base64 永不被引号坑。
echo "▶ 2/4 ssh 送 PowerShell 必须走 base64"
hits=$(grep -rn 'ssh .*pwsh -\(NoProfile \)\?-\?[Cc]ommand' scripts/ 2>/dev/null \
       | grep -v EncodedCommand | grep -v "^\s*#" || true)
[ -z "$hits" ] && ok "没有内联拼接的远端 PowerShell" || { note "有内联 -Command（应改 -EncodedCommand）"; echo "$hits" | head -5 | sed 's/^/       /'; }

echo "▶ 3/4 公开仓库里不许有他人身份信息"
ID_RE='卢智超|Administrator[^a-zA-Z].{0,20}(空密码|无密码|自动登录)|特征码(:|：) *[0-9]'
if hits=$( { grep -rnE "$ID_RE" \
          --include='*.md' --include='*.py' --include='*.sh' --include='*.js' \
          --include='*.log' --include='*.jsonl' --include='*.json' --include='*.txt' \
          --include='*.csv' --include='*.tsv' --include='*.yml' --include='*.yaml' --include='*.html' \
          --exclude-dir=worktrees . 2>/dev/null | grep -v '^\./\.git/' | grep -v 'lint-repo.sh'
        git ls-files '*.gz' '*.zst' | while IFS= read -r f; do
          case "$f" in
            (*.gz) gzip -dc "$f" ;;
            (*.zst) zstd -qdc "$f" ;;
          esac 2>/dev/null | LC_ALL=C grep -aqE "$ID_RE" && echo "$f (decompressed)"
        done
        command -v zstd >/dev/null || echo "zstd missing: the .zst files were not scanned (brew install zstd)"
      } ); [ -n "$hits" ]; then
  note "公开仓库里出现了他人身份信息、登录方式或游戏 UID（特征码后的数字）："
  sed 's/^/       /' <<<"$hits"
else
  ok "没有他人身份信息"
fi

echo "▶ 4/4 最新版 Python 严格编译 + 核心单测（一个接一个跑）"
if out=$("$RELAY_HOST_PY" -W error::SyntaxWarning -c "
import compileall, sys
ok = compileall.compile_dir('relay/ark_relay', quiet=1, force=True, legacy=False)
for f in ('relay/service.py', 'relay/boot_stages.py', 'relay/app_main.py', 'relay/run.py'):
    ok = compileall.compile_file(f, quiet=1, force=True) and ok
ok = compileall.compile_dir('packaging', quiet=1, force=True) and ok
ok = compileall.compile_dir('scripts', quiet=1, force=True) and ok
sys.exit(0 if ok else 1)" 2>&1); then
  ok "最新版 Python（$("$RELAY_HOST_PY" -V 2>&1)）严格编译通过"
else
  note "最新版 Python 严格编译失败"; sed 's/^/       /' <<<"$out" | tail -6
fi

if [ -n "${LINT_SKIP_TESTS:-}" ]; then
  echo "  ⏭ 核心单测已跳过（调用方自己会跑）"
elif ! RELAY_PY=$(scripts/mac/lib/relay-python.sh); then
  note "找不到最新版 Python 跑中继测试（见上），严禁退回系统旧版"
else
  # 开机自检、关机、断电保护、出事报警、补跑、铁律：一个接一个跑，低优先级，不和前台游戏抢。
  CORE_TESTS="test_selfcheck.py test_boot.py test_shutdown.py test_alarm.py test_makeup.py test_iron_rules_gate.py"
  bad_tests=""
  for name in $CORE_TESTS; do
    if ! out=$(cd relay/tests && nice -n 10 "$RELAY_PY" "$name" 2>&1); then
      bad_tests="$bad_tests $name"
      note "$name 没过："
      sed 's/^/       /' <<<"$(grep -E "✗|FAIL|Error" <<<"$out" | head -8)"
    fi
  done
  [ -z "$bad_tests" ] && ok "核心单测全过（${CORE_TESTS}）"
fi

echo
[ "$FAIL" = 0 ] && echo "✅ 仓库自检通过" || echo "❌ 有问题，先修再提交"
exit $FAIL
