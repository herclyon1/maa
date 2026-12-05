#!/usr/bin/env bash
# 把 relay/ 直推到游戏机并立即生效，每一步都核对，失败就非零退出。
#
# 为什么需要它：2026-08-20 晚一次 scp 静默失败——命令返回 0、文件却没过去，
# 服务重启后跑的还是旧代码，直到哈希对比才发现。自更新通道那天两扇门又同时
# 超时（raw + jsDelivr），所以"推 GitHub 等它自己更新"当晚根本不成立。
# 手动部署必须自带验证，否则"我以为部署了"比没部署更危险。
#
#   ARK_HOST=100.65.39.119 scripts/mac/deploy-relay.sh
#   scripts/mac/deploy-relay.sh --dry-run   # local gates 0-0.75 only (targeted tests by default; add --full for all 39 files)
#   scripts/mac/deploy-relay.sh --full      # include full test suite, deadcode, 0.6 branch scan & 5.75 E2 wait
#
set -euo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
MAC_PY="${MAC_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$MAC_PY" ]; then
  echo "  ✋ 找不到最新版 Homebrew Python（${MAC_PY}），部署取消" >&2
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

REDEPLOY=0
DRY_RUN=0
FULL_TESTS=0
for a in "$@"; do
  case "$a" in
    --redeploy) REDEPLOY=1 ;;
    --dry-run) DRY_RUN=1 ;;
    --full) FULL_TESTS=1 ;;
    *) echo "不认识的参数: $a" >&2; exit 2 ;;
  esac
done

# 非 dry-run 入口统一经过第 2 层北京时间断电硬锁（08:22:00–08:46:59 拦截，返回 RC=78）
if [ "$DRY_RUN" = 0 ]; then
  ARK_PC_LIB="$(dirname "${BASH_SOURCE[0]}")/lib/powercut-guard.sh"
  if [ -f "$ARK_PC_LIB" ]; then
    # shellcheck source=lib/powercut-guard.sh
    . "$ARK_PC_LIB"
    ark_powercut_guard 2 "deploy-relay.sh" || exit $?
  fi
fi

# A dry run stops before step 1, the first step that reaches the machine, so it needs no host.
if [ "$DRY_RUN" = 1 ]; then HOST="${ARK_HOST:-dry-run}"; else HOST="${ARK_HOST:-100.65.39.119}"; fi
USER_AT="Administrator@${HOST}"
# 跨境到乌鲁木齐，每次 ssh/scp 都要重新握手一次；这个脚本要跑四十多次，
# 光握手就占掉大半时间。开连接复用：第一次连上之后所有后续调用走同一条
# 通道，ControlPersist 让通道在脚本结束后再留一会儿，紧接着的 winrun 也蹭得上。
# 连接复用交给 ~/.ssh/config 里的 `Host ins` 那一段（ControlMaster/ControlPath/
# ControlPersist 都在那儿）。**这里不许再自带 ControlPath**：自带等于另开一条主连接，
# 和别的脚本、和我在命令行随手敲的 ssh 各连各的。2026-09-08 实测：不共享每次握手
# 2.3 秒，共享之后 0.37 秒——跨境每个远程操作都要先付这笔钱，一天付几百次。
SSH_OPTS=(-o ConnectTimeout=15)
REMOTE_DIR='C:/ProgramData/ark-relay'
# 游戏机现役中继无版本号滚动 Python 入口（彻底废弃 3.12.0 旧 automas\environment\python 路径）
PY='C:\Program Files\ArkRelay\runtime\python\python.exe'
# 两个绝对路径都要在任何 cd 之前算好。2026-08-26 我在 cd 之后才去解析
# "$(dirname "${BASH_SOURCE[0]}")"，相对路径当场失效，取日志那步静静失败了。
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../relay" && pwd)"

cd "$HERE"

if [ "$DRY_RUN" = 0 ]; then
  BRANCH=$(git -C "$HERE/.." symbolic-ref -q --short HEAD || true)
  if [ "$BRANCH" != main ]; then
    echo "  ✋ 请先切回并合进本地 main 分支再部署（当前：${BRANCH:-游离 HEAD}），避免部署提交落在孤立分支或覆盖本地 main" >&2
    exit 2
  fi
fi

# 分段计时。2026-08-31 用户说部署慢到承受不起，而当时谁也说不出慢在哪一段——
# 我第一次量到的 90 秒其实是在「更新说明为空」那道闸上中止的，压根没走到网络。
# 与其每次靠猜，不如每段都把秒数打出来。
_T0=$SECONDS; _TP=$SECONDS
lap() { printf '      （%d 秒）\n' "$((SECONDS-_TP))"; _TP=$SECONDS; }

# 为什么这道闸在最前面：2026-08-24 我在 test_preupdate_session.py 红着的时候
# 部署了一次，红灯是真的（run() 拆分后断言失效），只是我先按了部署。语法自检
# 拦不住这种——代码能编译，只是行为不对。测试全绿才准上机，没有例外。
# 测试能不能拦住，前提是它真的被执行。2026-08-27 连续三次把新写的测试函数
# 放在 `if __name__` 之后——从没运行过，却一路绿灯上了机器。
# 闸门自己会坏，而且坏了不吭声。每次部署前拿已知的坏样本验一遍：
# 拦不住的闸门比没有闸门更危险——它会让人以为这一类错已经不可能发生。
# The manifest first: step 1 rebuilds it anyway, but until 2026-11-17 gate 0 ran a self-check
# (guardcheck.sh, removed) that ran lint-repo on this tree, and lint check 13 refuses relay/ code
# that differs from manifest.json. A fix committed
# without rebuilding the manifest then stopped the deploy as a gate self-check that killed
# normal input (10-11 20:1x and 22:5x), which reads as a broken gate when nothing was broken.
# 中继测试统一用动态解析的最新版 Python，严禁退回系统自带旧版（scripts/mac/lib/relay-python.sh）
RELAY_PY=$("$HERE/../scripts/mac/lib/relay-python.sh") || { echo "  ✋ 找不到最新版 Python 跑中继测试，部署取消"; exit 1; }
export RELAY_PY
if [ "$DRY_RUN" = 0 ]; then
  "$MAC_PY" make-manifest.py > /dev/null
fi
# >>> test timing
# Speed gate (2026-10-06, after the user said at 02:58 that the suite takes too
# long to run after every change). Every test file's wall seconds are recorded and
# printed, and the deploy stops when one file takes more than TEST_FILE_MAX_S or
# the whole parallel run (8 at a time) more than TEST_WALL_MAX_S: a slow test gets
# fixed (profile it), not waited out. Timing is bash's own `time` keyword (bash
# 3.2 has it), so no extra process per test. This block is self-contained so it
# can be driven on its own with fake tests:
#   sed -n '/^# >>> test timing/,/^# <<< test timing/p' scripts/mac/deploy-relay.sh
TEST_FILE_MAX_S=10
# Measured: the parallel run took 12 s (09-08); 30 s is the limit this gate had before 13461598.
TEST_WALL_MAX_S=30
# run_one_test first waits while macOS runs the deploy at background priority (it does that only
# with a game in front; a background-priority process that starts programs can lock this Mac's
# macOS 27.2 beta kernel - froze 09-23, 10-10 twice, 10-14 19:52).
# wait_not_background: see scripts/mac/lib/wait-not-background.sh. Defined here (not sourced) because CI copies this block alone.
# Poll every 30 s. Measured: on 10-14 the background spells lasted 56 s to 2 min 56 s (runningboardd
# log 19:40:44-19:42:55, 19:46:21-19:47:17, 19:47:31-19:50:27), so 30 s resumes within about half of the
# shortest one and costs one ps every 30 s while waiting.
wait_not_background() {
  [ "$(uname -s)" = Darwin ] || return 0
  local p said=""
  while p=$(ps -o pri= -p $$ 2>/dev/null) && p=${p// /} && [ -n "$p" ] && [ "$p" -le 4 ]; do
    [ -n "$said" ] || { echo "  · macOS put this run at background priority (a game is in front); waiting until it is not (scripts/mac/lib/wait-not-background.sh)" >&2; said=1; }
    # Measured: 10-14 background spells lasted 56 s to 2 min 56 s (see the note above the function).
    sleep "${WAIT_BG_POLL_S:-30}"
  done
}
export -f wait_not_background
# $1 a test file, $2 where its output goes. Appends "<seconds> <name> <cpu seconds>"
# to $TEST_TIMES (when set) and returns the test's own exit status. The CPU seconds
# (user + sys) are what test_speed_gate falls back on for the whole run when the Mac
# is busy with something else; a caller's own timed_test may leave them out.
timed_test() {
  local t rc=0 TIMEFORMAT='%2R %2U %2S'
  t=$( { time "$RELAY_PY" "$1" >"$2" 2>&1; } 2>&1 ) || rc=$?
  if [ -n "${TEST_TIMES:-}" ]; then
    printf '%s\n' "$t" | tr ',' '.' \
      | LC_ALL=C awk -v n="$(basename "$1")" '{ printf "%s %s %.2f\n", $1, n, $2 + $3 }' >>"$TEST_TIMES"
  fi
  return "$rc"
}
run_one_test() {
  local f="$1" out log rc=0
  wait_not_background
  log=$(mktemp)
  timed_test "$f" "$log" || rc=$?
  out=$(cat "$log")
  rm -f "$log"
  if [ "$rc" != 0 ] || ! grep -qiE "passed|^PASS" <<<"$(tail -1 <<<"$out")"; then
    printf '  ✗ %s\n' "$(basename "$f")"
    tail -3 <<<"$out" | sed 's/^/      /'
    return 1
  fi
}
# The test files named on stdin, 8 at a time. Their output goes to $1, the wall
# seconds of the whole run to $2; the exit status is xargs's (non-zero when any
# test failed).
run_tests_timed() {
  local TIMEFORMAT=%2R
  { time xargs -P 8 -I{} bash -c 'run_one_test "$1"' _ {} >"$1" 2>&1; } 2>"$2"
}
# $1 the "<seconds> <name>" lines, $2 the wall-seconds file. Prints every file's
# seconds, slowest first; returns 1, saying why, when a file or the whole run went
# over its limit or the timings are missing. A decimal comma (some locales) is
# read as a point.
test_speed_gate() {
  local times="$1" wall slow
  wall=$(tail -1 "$2" 2>/dev/null | tr ',' '.' | tr -d ' ')
  if [ ! -s "$times" ] || [ -z "$wall" ]; then
    echo "  ✗ the test timings were not recorded ($times, $2)"
    return 1
  fi
  echo "  seconds per test file, slowest first (limits: ${TEST_FILE_MAX_S} s a file, ${TEST_WALL_MAX_S} s the run; this run ${wall} s):"
  tr ',' '.' <"$times" | LC_ALL=C sort -k1,1nr \
    | LC_ALL=C awk '{ cell[NR % 3] = sprintf("%6.2f %s", $1, $2) }
                    NR % 3 == 0 { printf "   %-42s%-42s%s\n", cell[1], cell[2], cell[0] }
                    END { if (NR % 3 == 1) printf "   %s\n", cell[1]
                          if (NR % 3 == 2) printf "   %-42s%s\n", cell[1], cell[2] }'
  # Wall seconds measure the Mac as much as the test: 2026-10-10 evening, with the
  # user's own game client running on it, files that take 5 s alone took 20-47 s and
  # the run 93-120 s (21 s idle), and three deploys in a row stopped here. So a file
  # over the limit is timed again on its own, and only that time counts; the run, when
  # over its wall limit, is judged by the CPU its tests used, spread over the 8 at a
  # time it runs. A test that is slow on an idle Mac is stopped exactly as before.
  local name secs alone slow="" cpu
  for name in $(tr ',' '.' <"$times" | LC_ALL=C awk -v max="$TEST_FILE_MAX_S" '$1 > max { print $2 }'); do
    if [ ! -f "${TEST_DIR:-tests}/$name" ]; then
      slow="$slow$name ($(LC_ALL=C awk -v n="$name" '$2 == n { print $1 }' "$times") s) "
      continue
    fi
    alone=$( { TIMEFORMAT=%2R; time "$RELAY_PY" "${TEST_DIR:-tests}/$name" >/dev/null 2>&1; } 2>&1 | tr ',' '.')
    secs=$(LC_ALL=C awk -v n="$name" '$2 == n { print $1 }' "$times")
    echo "  · $name: ${secs} s with the others, ${alone} s on its own"
    if LC_ALL=C awk -v a="$alone" -v max="$TEST_FILE_MAX_S" 'BEGIN { exit !(a > max) }'; then
      slow="$slow$name (${alone} s on its own) "
    fi
  done
  if [ -n "$slow" ]; then
    echo "  ✗ over ${TEST_FILE_MAX_S} s: ${slow}"
    return 1
  fi
  if LC_ALL=C awk -v w="$wall" -v max="$TEST_WALL_MAX_S" 'BEGIN { exit !(w > max) }'; then
    cpu=$(tr ',' '.' <"$times" | LC_ALL=C awk 'NF < 3 { bad = 1 } { s += $3 } END { if (!bad && NR) printf "%.1f", s / 8 }')
    if [ -n "$cpu" ] && LC_ALL=C awk -v c="$cpu" -v max="$TEST_WALL_MAX_S" 'BEGIN { exit !(c <= max) }'; then
      echo "  · the run took ${wall} s on a busy Mac; its tests used ${cpu} s of CPU at 8 at a time, within ${TEST_WALL_MAX_S} s"
    else
      echo "  ✗ the tests together took ${wall} s, over ${TEST_WALL_MAX_S} s${cpu:+ (CPU at 8 at a time: ${cpu} s)}"
      return 1
    fi
  fi
}
export -f timed_test run_one_test
# <<< test timing

GATED=$(mktemp -d)
trap 'rm -rf "$GATED"' EXIT
export TEST_TIMES="$GATED/times"

if [ "$FULL_TESTS" = 1 ]; then
  echo "▶ 0/5 全量本地三道闸并行（死代码 · 全量回归 · 语法）"
  ( "$MAC_PY" "$HERE/../scripts/mac/lib/deadcode.py" "$HERE" "$HERE/../scripts" \
        >"$GATED/dead.out" 2>&1
    echo $? >"$GATED/dead.rc" ) &
  ( printf '%s\n' tests/test_*.py \
      | run_tests_timed "$GATED/tests.out" "$GATED/tests.wall"
    echo $? >"$GATED/tests.rc"
    printf '%s\n' tests/test_*.py | grep -c . | tr -d ' ' >"$GATED/tests.n" ) &
  ( "$RELAY_PY" -m py_compile ark_relay/*.py ark_relay/core/*.py ark_relay/features/*.py service.py boot_stages.py run.py \
        >"$GATED/cov.out" 2>&1
    echo $? >"$GATED/cov.rc" ) &
  wait

  if [ "$(cat "$GATED/dead.rc" 2>/dev/null || echo 1)" != 0 ]; then
    sed 's/^/    /' "$GATED/dead.out"
    echo "  ✋ 部署已取消：上面这些代码写了等于没写。"
    exit 1
  fi
  echo "  $(tail -1 "$GATED/dead.out")"

  if [ "$(cat "$GATED/tests.rc" 2>/dev/null || echo 1)" != 0 ]; then
    cat "$GATED/tests.out"
    echo "  ✋ 有测试没过（见上）。"
    echo "     部署已取消。先修测试，或者确认这些断言本身该更新。"
    exit 1
  fi
  echo "  $(cat "$GATED/tests.n" 2>/dev/null || ls tests/test_*.py | wc -l | tr -d ' ') 个测试全过（全量）"
  if ! test_speed_gate "$TEST_TIMES" "$GATED/tests.wall"; then
    echo "  ✋ Deploy cancelled: the tests are too slow (see above). Make the slow file faster -"
    echo "     profile it first; the limits are TEST_FILE_MAX_S / TEST_WALL_MAX_S in this script."
    exit 1
  fi

  cat "$GATED/cov.out"
  if [ "$(cat "$GATED/cov.rc" 2>/dev/null || echo 1)" != 0 ]; then
    echo "  ✋ 中继代码语法不过（见上），不给部署。" >&2
    exit 8
  fi
else
  # 默认只跑与本次改动直接相关的测试（串行单个执行，避免游戏在前台时并行起 8 个进程卡死或等全量 39 个）
  echo "▶ 0/5 快速定向校验（语法 · 改动相关单测，全量加 --full）"
  if ! "$RELAY_PY" -m py_compile ark_relay/*.py ark_relay/core/*.py ark_relay/features/*.py service.py boot_stages.py run.py >"$GATED/cov.out" 2>&1; then
    cat "$GATED/cov.out"
    echo "  ✋ 中继代码语法不过（见上），不给部署。" >&2
    exit 8
  fi
  TARGET_TESTS=$("$MAC_PY" - "$HERE/.." <<'PY'
import subprocess, sys
from pathlib import Path

root = Path(sys.argv[1])
tests_dir = root / "relay" / "tests"
changed = set()
for cmd in (
    ["git", "-C", str(root), "diff", "--name-only", "origin/main..HEAD"],
    ["git", "-C", str(root), "diff", "--name-only"],
    ["git", "-C", str(root), "diff", "--cached", "--name-only"],
):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode == 0:
        changed.update(ln.strip() for ln in r.stdout.splitlines() if ln.strip())
if not changed:
    r = subprocess.run(["git", "-C", str(root), "diff", "--name-only", "HEAD~1..HEAD"], capture_output=True, text=True)
    if r.returncode == 0:
        changed.update(ln.strip() for ln in r.stdout.splitlines() if ln.strip())

picked = set()
for rel in changed:
    p = Path(rel)
    if rel.startswith("relay/tests/test_") and rel.endswith(".py") and (root / rel).exists():
        picked.add(f"tests/{p.name}")
    if rel.startswith("relay/ark_relay/") and rel.endswith(".py"):
        cand = tests_dir / f"test_{p.stem}.py"
        if cand.exists():
            picked.add(f"tests/{cand.name}")
        if p.name == "statestore.py":
            picked.add("tests/test_statestore_wal.py")
    if rel in ("relay/USER-SWITCHES.txt", "relay/ark_relay/core/texts.py"):
        picked.add("tests/test_texts.py")
    if p.name in ("shutdown.py", "report.py", "modes.py", "deploy-relay.sh", "powercut-guard.sh", "powercut_guard.py"):
        picked.add("tests/test_iron_rules_gate.py")
    if rel.startswith("scripts/mac/"):
        picked.add("tests/test_ops_gates.py")
    if rel == "scripts/windows/machinecheck_wait.py":
        picked.add("tests/test_selfcheck.py")

existing = [t for t in sorted(picked) if (root / "relay" / t).exists()]
if not existing:
    existing = [t for t in ("tests/test_shutdown.py", "tests/test_iron_rules_gate.py") if (root / "relay" / t).exists()]
print("\n".join(existing))
PY
)
  TCOUNT=0
  TNAMES=""
  while IFS= read -r tf; do
    [ -n "$tf" ] || continue
    TCOUNT=$((TCOUNT + 1))
    TNAMES="${TNAMES:+$TNAMES }$(basename "$tf")"
    rc=0
    "$RELAY_PY" "$tf" >"$GATED/one.out" 2>&1 || rc=$?
    if [ "$rc" != 0 ] || ! grep -qiE "passed|^PASS" <<<"$(tail -1 <"$GATED/one.out")"; then
      printf '  ✗ %s\n' "$(basename "$tf")"
      cat "$GATED/one.out" | sed 's/^/      /'
      echo "  ✋ 定向测试没过，部署已取消。"
      exit 1
    fi
    printf '  ✓ %s\n' "$(basename "$tf")"
  done <<<"$TARGET_TESTS"
  echo "  定向测试全过（${TCOUNT} 个：${TNAMES}）"
fi

lap
# ── 0.5 闸：更新说明必须是新的 ──────────────────────────────
# 2026-08-26 用户当场指出：「你的更新内容不能一直都是一样的，我看你更新了
# 两次，第二次还在用旧的内容」。说明是静态文件，不换内容就会一直播报同一份，
# 而**陈旧的说明比没有说明更糟**——它看起来像是新的。
#
# 所以：这次的说明和上次部署的一字不差就拒绝部署。
# 真要重推同一份改动（比如部署链路本身出问题在反复试），加 --redeploy。
NOTES="$HERE/RELEASE-NOTES.md"
NOTES_STAMP="$HERE/state/last-deployed-notes.sha1"
if [ "$DRY_RUN" = 0 ]; then
  mkdir -p "$HERE/state"
fi
# A dry run announces nothing, so it reports this gate and goes on.
if [ "$DRY_RUN" = 1 ]; then
  if [ -s "$NOTES" ]; then echo "    （dry run）更新说明有 $(wc -l <"$NOTES" | tr -d ' ') 行"
  else echo "    （dry run）更新说明是空的：真部署会在这里停（exit 7）"; fi
elif [ ! -s "$NOTES" ]; then
  echo "  ✋ relay/RELEASE-NOTES.md 是空的（上次部署后自动清空的，不是丢了）。" >&2
  echo "     用人话写清楚**这次**改了什么——只写新增的，不要重复上次播报过的。" >&2
  echo "     写完再部署。这段文字就是用户会收到的那条通知。" >&2
  exit 7
fi
NOTES_SHA=$(shasum -a 1 "$NOTES" | awk '{print $1}')
LAST_SHA=$(cat "$NOTES_STAMP" 2>/dev/null || echo "")
if [ "$NOTES_SHA" = "$LAST_SHA" ] && [ "$REDEPLOY" != "1" ] && [ "$DRY_RUN" != 1 ]; then
  echo "  ✋ RELEASE-NOTES.md 和上次部署的一字不差。" >&2
  echo "     这次改了什么？写进 relay/RELEASE-NOTES.md，用人话。" >&2
  echo "     确实是重推同一份改动的话：$0 --redeploy" >&2
  exit 8
fi

lap
# ── 0.6 gate: no finished relay fix left on a branch ──
# On 10-11 23 local branches held relay changes that never reached main; one of them
# (relay2-mxuquit-1010, a4be51cb) fixed the Endfield hang on 10-10, was never merged,
# and the group kept getting the alarm. Every branch commit touching relay/ or
# scripts/windows/ that is neither in main (nor on HEAD, which this deploy pushes to
# main) nor in docs/UNMERGED-REVIEWED.txt stops the deploy. Rules: lib/unmerged_fixes.py.
echo "▶ 0.6/5 分支上没进 main 的中继修改（默认跳过；需要全仓分支排查加 --full）"
if [ "$FULL_TESTS" = 1 ]; then
  if UNMERGED_OUT=$("$MAC_PY" "$HERE/../scripts/mac/lib/unmerged_fixes.py" 2>&1); then
    echo "    $(tail -1 <<<"$UNMERGED_OUT")"
  elif [ "$DRY_RUN" = 1 ]; then
    # A dry run checks this branch's code, not what main is missing from other branches.
    echo "    （dry run）$(grep -c . <<<"$UNMERGED_OUT") 行没进 main 的中继修改：真部署会在这里停（exit 1）"
  else
    echo "  ✋ 还有做好却没装上的中继修改（分支 · 提交 · 标题）：" >&2
    printf '%s\n' "$UNMERGED_OUT" | sed 's/^/    /' >&2
    echo "     部署已取消。逐条合进 main，或读过两边的改动后登记进 docs/UNMERGED-REVIEWED.txt。" >&2
    exit 1
  fi
else
  echo "    已跳过（当前改动已审；需要核 600+ 历史分支加 --full）"
fi

lap
# ── 0.75 gate: pre-deploy replay (E1, one of the two hard gates the user added 2026-10-06) ──
# Run outcome / errwatch offline over *this* version and count the group pushes; any
# push refuses the deploy, listing each one with its source line. The replay input
# is the checked-in real log fragments (tests/fixtures/): today's three false-alarm
# classes - the OK-WW weekly waveplate shortage (a pyappify-update changelog line
# that mentioned 结晶波片不足 was hit by the whole-log substring match), the WuWa
# calendar cross-check, and the shutdown snapshot skip.
# The old code pushes on these fragments (replay non-zero stops it); this version
# must push 0 to pass.
# Why not the whole 2-day relay.log: it holds hundreds of real errors, so a whole-log
# replay is never 0 and the deploy could never pass. The replay runs the three
# false-alarm classes verbatim, and the bar is exact: this version must not push
# these lines again. Extra logs for one run: REPLAY_LOGS="a.log b.log" scripts/mac/deploy-relay.sh
echo "▶ 0.75/5 部署前回放（outcome / errwatch 离线跑这一版，有推送就拒绝）"
if REPLAY_OUT=$("$RELAY_PY" -m ark_relay.features.selfcheck \
      tests/fixtures/okww-1006-run.log \
      tests/fixtures/relay-1006-false-alarms.log \
      ${REPLAY_LOGS:-} 2>&1); then
  echo "    回放通过：真日志片段推 0 条，这一版不会误报进群"
else
  echo "  ✋ 回放不通过：这一版代码会把这些推进群（每条带来源行）：" >&2
  printf '%s\n' "$REPLAY_OUT" | sed 's/^/    /' >&2
  echo "     部署已取消。先把这几行变成不推，再重跑。" >&2
  exit 10
fi

lap
if [ "$DRY_RUN" = 1 ]; then
  echo "✅ dry run: local gates 0-0.75 passed; stopping before step 1 (nothing sent to the machine or COS)"
  exit 0
fi
echo "▶ 1/5 重建 manifest"
"$MAC_PY" make-manifest.py

FILES=$("$MAC_PY" -c "import json;print(' '.join(json.load(open('manifest.json'))['files']))")

lap
# How long the watch after the restart lasts. Set here, before either layout's steps:
# lib/deploy-pkg.sh reads it too, and with `set -u` an unset WATCH_S killed the
# installed-relay deploy right after its restart, before the watch and COS (10-11).
WATCH_S="${WATCH_S:-120}"
echo "▶ 2/5 机器上是哪种中继"
# Everything below pushes into C:\ProgramData\ark-relay and restarts the Windows
# service ark-relay. On a machine switched to the installed relay (packaging/switch.py:
# task \ArkRelay\main + service ArkRelayWatchdog) that folder is data only - the code
# that runs is {app}\versions\<n>\ (relay/pkg_layout.py) - and the old service is
# disabled. Pushing there would pass the hash check and restart nothing that reads it:
# a deploy that only looks done (08-20). So that machine takes its own steps 3-5.2
# (scripts/mac/lib/deploy-pkg.sh: a new version folder, current.txt switched only after
# every hash matched, the previous folder as the way back; COS still only after the
# watch). In use = its task or its watchdog enabled:
# `switch.py revert` disables both and leaves them registered (same test as estop.sh).
read -r -d '' LAYOUT_PS1 <<'PS1' || true
$task = Get-ScheduledTask -TaskPath '\ArkRelay\' -TaskName 'main' -ErrorAction SilentlyContinue
$wd = Get-Service ArkRelayWatchdog -ErrorAction SilentlyContinue
if (($task -and "$($task.State)" -ne 'Disabled') -or ($wd -and "$($wd.StartType)" -ne 'Disabled')) {
  'LAYOUT=pkg' } else { 'LAYOUT=legacy' }
PS1
LAYOUT=$(ssh "${SSH_OPTS[@]}" "$USER_AT" \
  "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -EncodedCommand $(printf '%s' "$LAYOUT_PS1" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')" \
  2>/dev/null | tr -d '\r' | sed -n 's/^LAYOUT=//p' | head -1 || true)
case "$LAYOUT" in
  legacy) echo "    老服务 ark-relay，照常直推" ;;
  pkg) echo "    安装版中继（计划任务 \\ArkRelay\\main + 看门服务），推进新的版本文件夹" ;;
  *)
    echo "  ✋ 没问到机器上是哪种中继（连不上？），什么都没改" >&2
    exit 5 ;;
esac

lap
# Steps 3-5.2, and what the steps after read from them (VER, LOGB64, CHANGED, the smoke's
# interpreter and arguments, the state dir): the installed relay's own, or the old service's.
SMOKE_PY="\"$PY\""; SMOKE_ARGS=""; MC_STATE_ARG='"C:\ProgramData\ark-relay\state"'
# Set by the installed relay's watchdog step (lib/deploy-pkg.sh 5.3) when the watchdog
# service's file could not be updated; read after the smoke and COS (exit 14). Set here
# for both layouts: under `set -u` an unset one would kill the old layout's deploy.
WATCHDOG_FAIL_WHY=""
if [ "$LAYOUT" = pkg ]; then
  # shellcheck source=lib/deploy-pkg.sh
  source "$HERE/../scripts/mac/lib/deploy-pkg.sh"
else
# 远端算哈希：用 AUTO-MAS 自带的 python，避免 certutil 的 GBK 输出问题。
cat > /tmp/ark-verify.py <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(r"C:\ProgramData\ark-relay")
want = json.loads((root / "_manifest_check.json").read_text(encoding="utf-8"))["files"]
listing = "--list" in sys.argv
bad = []
for rel, sha in want.items():
    p = root / rel
    got = hashlib.sha1(p.read_bytes()).hexdigest() if p.exists() else "MISSING"
    if got != sha:
        bad.append(rel if listing else f"{rel}: {got[:8]} != {sha[:8]}")
if listing:
    # 只报差异，退出码恒 0——这一趟是用来决定推哪些文件的，不是判决。
    print("\n".join(bad))
    sys.exit(0)
print("MISMATCH " + "; ".join(bad) if bad else f"HASH-OK {len(want)}")
sys.exit(1 if bad else 0)
PY

echo "▶ 3/5 推送 $(wc -w <<<"$FILES") 个文件"
# One round trip for all the preparation (2026-09-18: this used to be four -
# mkdir, check dirs, scp manifest, scp verify script, then the diff - each paying
# the cross-border handshake and command start-up): the helper files ride in on
# the same tar stream, and the directory creation, the check and the hash diff
# run in one remote command.
DIRS=$(printf '%s\n' $FILES | xargs -n1 dirname | sort -u | grep -v '^\.$' || true)
MKDIRS=""; CHECK=""
for d in $DIRS; do
  win="${REMOTE_DIR//\//\\}\\${d//\//\\}"
  MKDIRS="${MKDIRS}${MKDIRS:+ & }if not exist \"$win\" mkdir \"$win\""
  CHECK="${CHECK}${CHECK:+ & }if not exist \"$win\" (echo MISSING $d)"
done
PREP="${MKDIRS:+$MKDIRS & }${CHECK:+$CHECK & }"
if ! out=$(ssh "${SSH_OPTS[@]}" "$USER_AT" "${PREP}echo PREP-OK" 2>&1 | tr -d '\r'); then
  echo "  ✋ 机器上建目录失败：$out" >&2
  exit 5
fi
if grep -q MISSING <<<"$out"; then
  echo "  ✋ 机器上这些目录没建起来：$(grep MISSING <<<"$out")" >&2
  exit 5
fi
cp manifest.json /tmp/_manifest_check.json
CHANGED=$( (cd /tmp && COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - _manifest_check.json ark-verify.py) \
  | ssh "${SSH_OPTS[@]}" "$USER_AT" "tar xzf - -C ${REMOTE_DIR} && move /Y ${REMOTE_DIR//\//\\}\\ark-verify.py C:\\Users\\Administrator\\ark-verify.py >nul && \"$PY\" -X utf8 C:\\Users\\Administrator\\ark-verify.py --list" 2>/dev/null | tr -d '\r')
# >>> deploy watch: snapshot
# The way back is made before anything is overwritten (deploy_watch.py, step 5.2):
# the files this deploy is about to replace and the current code version go to
# BACKUP_DIR. No way back, no deploy.
WATCH_PY='C:\Users\Administrator\ark-deploy-watch.py'
BACKUP_DIR='C:\ProgramData\ark-relay-deploy-prev'
if ! scp -q "${SSH_OPTS[@]}" "$HERE/../scripts/windows/deploy_watch.py" \
     "${USER_AT}:C:/Users/Administrator/ark-deploy-watch.py"; then
  echo "  ✋ 退回用的脚本没送上机器——没有退路就不上线" >&2
  exit 5
fi
trap 'rm -rf "$GATED"; ssh "${SSH_OPTS[@]}" "$USER_AT" "del $WATCH_PY" >/dev/null 2>&1 || true' EXIT
SNAP=$(printf '%s\n' $CHANGED | ssh "${SSH_OPTS[@]}" "$USER_AT" \
  "\"$PY\" -X utf8 $WATCH_PY snapshot ${REMOTE_DIR//\//\\} $BACKUP_DIR" 2>&1 | tr -d '\r' || true)
if ! grep -q '^SNAPSHOT ' <<<"$SNAP"; then
  echo "  ✋ 上一版没存下来——没有退路就不上线：" >&2
  printf '%s\n' "$SNAP" | tail -5 | sed 's/^/      /' >&2
  exit 5
fi
PREV_VER=$(awk '/^SNAPSHOT /{print $3}' <<<"$SNAP")
echo "    上一版已存好（$(awk '/^SNAPSHOT /{print $2}' <<<"$SNAP") 个要被覆盖的文件，版本 ${PREV_VER}）"
# <<< deploy watch: snapshot
if [ -z "$CHANGED" ]; then
  echo "    机器上的文件和本地一致，无需推送"
else
  echo "    需要推送 $(printf '%s\n' "$CHANGED" | grep -c .) 个（共 $(wc -w <<<"$FILES") 个）"
  # **一条流推完，不要一个文件一次 scp。** 2026-09-08 量的：复用连接的前提下，
  # 每个 scp 仍要 1.7 秒（跨境 190ms 往返 × 每次会话建立的那几个来回），
  # 71 个文件推了 119 秒，占整趟部署的三分之二；同样这 71 个文件用一条
  # tar 管道 **2 秒**。判据一个字没松：推完那道逐文件哈希核对照跑。
  # Windows 10 起自带 bsdtar（C:\Windows\System32\tar.exe），所以两头都有 tar。
  # COPYFILE_DISABLE + --no-mac-metadata：macOS 的 tar 默认会把扩展属性打成
  # `._文件名` 一并塞进包里。2026-09-08 第一次用打包推送就在机器上撒了 18 个
  # `._xxx.py`，而逐文件哈希核对**发现不了**——它只检查清单里有的文件，
  # 多出来的东西它不看。是机器上那道冒烟（挨个 import）把它们抓出来的。
  if ! COPYFILE_DISABLE=1 tar --no-mac-metadata -czf - $CHANGED \
       | ssh "${SSH_OPTS[@]}" "$USER_AT" "tar xzf - -C ${REMOTE_DIR}"; then
    echo "    ⚠️ 打包推送失败，退回一个一个推（会慢很多，顺便看看机器上 tar 还在不在）" >&2
    for f in $CHANGED; do
      scp -q "${SSH_OPTS[@]}" "$f" "${USER_AT}:${REMOTE_DIR}/${f}" || {
        echo "  ✋ 推 $f 失败" >&2; exit 5; }
    done
  fi
fi

lap
echo "▶ 4/5 逐文件核对哈希"
# 清单和校验脚本在第 3 步已经送上去了，而清单是第 1 步生成的、中间不会变，
# 所以这里**不再重送一遍**。2026-09-08 量的：跨境每次 scp 1.7 秒（即使复用连接，
# 它也要另谈一条 SFTP 通道），这一对白送两遍就是 3.4 秒。
ssh "${SSH_OPTS[@]}" "$USER_AT" "\"$PY\" -X utf8 C:\\Users\\Administrator\\ark-verify.py"
ssh "${SSH_OPTS[@]}" "$USER_AT" \
  "del C:\\Users\\Administrator\\ark-verify.py & del ${REMOTE_DIR//\//\\}\\_manifest_check.json" >/dev/null 2>&1 || true

lap
echo "▶ 4.5/5 写入代码版本号（否则自更新会拿旧清单把这次部署顶回去）"
# 手动部署之后必须把本地 manifest 的版本号刻到机器上。不写的话，机器的
# code-version 还停在上一次自更新的值，下次启动时某扇缓存落后的门给一份
# 更旧（甚至没有版本号）的 manifest，自更新就会认为"机器落后了"，把刚
# 部署好的文件覆盖回旧版——2026-08-21 就这么被静默降级过一次。
VER=$("$MAC_PY" -c "import json;print(json.load(open('manifest.json'))['version'])")
# 走中继自己的写入路径与游戏机最新运行环境 Python，严禁再用 3.12.0 旧路径。
if ! ssh "${SSH_OPTS[@]}" "$USER_AT" \
  "\"$PY\" -c \"import sys; sys.path.insert(0, r'C:\\ProgramData\\ark-relay'); from pathlib import Path; from ark_relay.core.statestore import StateStore; StateStore(Path(r'C:\\ProgramData\\ark-relay\\state')).set('versions', 'code', '$VER')\"" >/dev/null; then
  echo "✋ 代码版本号没写进去——下次开机自更新可能把这次部署顶回旧版" >&2
  exit 8
fi
echo "    code-version = $VER"

lap
echo "▶ 5/5 重启服务并确认真的起来了"
# Wait until the service has really stopped, start it, poll until RUNNING; not up means a non-zero exit.
# Tailing the log is not a confirmation.

# 整个停—等—清—起—等，一次往返在机器上做完。
# 原来是 stop 一次 ssh，然后每 2 秒 sc query 一次直到 STOPPED，start 再来一遍，
# 一次部署二十来个跨境往返，光这一段 54 秒。判据一条没松：
# 还是要真的等到 STOPPED 才启动，还是要等到 RUNNING 才算成功，
# 起不来照样非零退出——只是等待发生在机器本地，不再是跨境轮询。
# __pycache__ 里的旧 .pyc 会盖住新代码，必须在启动之前清掉。
read -r -d '' RESTART_PS1 <<'PS1' || true
$ErrorActionPreference = 'Continue'
$svc = Get-Service ark-relay -ErrorAction SilentlyContinue
if (-not $svc) { Write-Output 'STATE=NOTFOUND'; exit 0 }
if ($svc.Status -ne 'Stopped') {
  # 用 sc.exe 而不是 Stop-Service：Stop-Service **自己会阻塞等待**，
  # 服务不响应它就一直等下去——2026-08-31 一上午四次部署各卡十分钟，
  # 根源就在这里。sc stop 只是把停止请求投递出去，等待由下面这段自己控制。
  & sc.exe stop ark-relay | Out-Null
  $deadline = (Get-Date).AddSeconds(25)
  while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 800
    $svc.Refresh()
    if ($svc.Status -eq 'Stopped') { break }
  }
}
$svc.Refresh()
if ($svc.Status -ne 'Stopped') {
  # 等不到就强杀。2026-08-31 连着三次卡在 STOP_PENDING，每次白等十分钟——
  # 服务里有个挂在网络读上的线程，Stop-Service 等不下来。代码已经修过
  # （读超时 + 重连补漏），这里是兜底：卡住时部署不该整个瘫掉。
  $p = Get-CimInstance Win32_Service -Filter "Name='ark-relay'" -EA SilentlyContinue
  if ($p -and $p.ProcessId -gt 0) {
    Stop-Process -Id $p.ProcessId -Force -EA SilentlyContinue
    Start-Sleep -Seconds 3
  }
  $svc.Refresh()
}
Write-Output ("STOPPED_OK=" + ($svc.Status -eq 'Stopped'))
Remove-Item 'C:\ProgramData\ark-relay\ark_relay\__pycache__\*.pyc' `
  -Force -ErrorAction SilentlyContinue
# The watch (step 5.2) reads the log from this moment on.
Write-Output ("T0=" + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'))
Start-Service ark-relay -ErrorAction SilentlyContinue
try { $svc.WaitForStatus('Running', [TimeSpan]::FromSeconds(40)) } catch {}
$svc.Refresh()
Write-Output ("STATE=" + $svc.Status)
# 顺手把日志尾巴带回来，省一次跨境往返。
# base64 是纯 ASCII，绕开「中文穿过 936 控制台」那一层——winrun 存在的
# 理由是同一件事，只是这里已经在机器上了，不必再跑一趟。
Start-Sleep -Seconds 3
try {
  $tail = Get-Content 'C:\ProgramData\ark-relay\relay.log' -Tail 6 -Encoding utf8
  $joined = ($tail -join "`n")
  Write-Output ("LOG=" + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($joined)))
} catch {}
PS1
# 闸门要求：送到机器上的 PowerShell 一律走 base64，不许内联拼接。
ENC=$(printf '%s' "$RESTART_PS1" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')
restart_service() {
  OUT=$(ssh "${SSH_OPTS[@]}" "$USER_AT" \
    "\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\" -NoProfile -EncodedCommand $ENC" \
    2>/dev/null | tr -d '\r')
  STATE=$(sed -n 's/^STATE=//p' <<<"$OUT")
  T0=$(sed -n 's/^T0=//p' <<<"$OUT")
}
restart_service
grep -q 'STOPPED_OK=True' <<<"$OUT" \
  && echo "    停止确认：STOPPED" \
  || echo "    停止确认：没等到 STOPPED（继续尝试启动了）"

if [ "$STATE" != "Running" ]; then
  echo "  ✋ ark-relay 没能启动（当前状态 ${STATE:-未知}）。" >&2
  echo "     代码已经推上去了，但服务是停的——通知链路是断的，必须立刻处理：" >&2
  echo "     ssh $USER_AT 'sc start ark-relay'" >&2
  exit 6
fi
echo "    启动确认：RUNNING"

# 日志尾巴已经跟着重启那次调用一起回来了（base64，绕开 936 控制台）。
# 原来这里是 sleep 10 再跑一趟 winrun --get，光这两步就二三十秒，
# 而这一整段的产出只是给人看六行日志。
if LOGB64=$(sed -n 's/^LOG=//p' <<<"$OUT") && [ -n "$LOGB64" ]; then
  printf '%s' "$LOGB64" | base64 -d 2>/dev/null | sed 's/^/    /' \
    || echo "    （日志解码失败，不影响部署结果——服务状态上面已确认）"
else
  echo "    （没取到日志，不影响部署结果——服务状态上面已确认）"
fi

# >>> deploy watch: watch
# 2026-10-10 16:27 a deploy left a relay that crashed a few seconds after every
# start - 17 restarts in five minutes - and this script printed green, because
# each restart came up RUNNING first. So before COS gets this version and before
# 部署完成: two minutes of watching (deploy_watch.py). A restart, a self-check
# that is not all green, or no 「已挂上 AUTO-MAS 进程句柄」 puts the previous
# version back by itself and fails the deploy (exit 12; 13 when the previous
# version does not hold either). 验收 10-10 17:3x.
WATCH_S="${WATCH_S:-120}"
echo "▶ 5.2/5 上线后盯到稳（不重启满 24 秒即过，最多 ${WATCH_S} 秒，开机预更新在跑就再等它跑完；不许重启、开机自检要全过、要挂上调度程序句柄）"
WATCH_OUT=$(mktemp)
ssh "${SSH_OPTS[@]}" "$USER_AT" \
  "\"$PY\" -X utf8 $WATCH_PY watch C:\\ProgramData\\ark-relay\\relay.log \"$T0\" $WATCH_S deploy --root ${REMOTE_DIR//\//\\}" 2>&1 \
  | tr -d '\r' | tee "$WATCH_OUT" | sed 's/^/    /' || true
if ! grep -q '^WATCH_OK' "$WATCH_OUT"; then
  echo "❌❌ 上线后没稳住：$(sed -n 's/^WATCH_FAIL //p' "$WATCH_OUT" | tail -1)"
  echo "▶ 自动退回上一版 $PREV_VER"
  RESTORED=$(ssh "${SSH_OPTS[@]}" "$USER_AT" \
    "\"$PY\" -X utf8 $WATCH_PY restore ${REMOTE_DIR//\//\\} $BACKUP_DIR" 2>&1 | tr -d '\r' || true)
  printf '%s\n' "$RESTORED" | tail -3 | sed 's/^/    /'
  restart_service
  echo "    退回后服务状态：${STATE:-未知}"
  ssh "${SSH_OPTS[@]}" "$USER_AT" \
    "\"$PY\" -X utf8 $WATCH_PY watch C:\\ProgramData\\ark-relay\\relay.log \"$T0\" 60 rollback $PREV_VER" 2>&1 \
    | tr -d '\r' | tee "$WATCH_OUT" | sed 's/^/    /' || true
  if grep -q '^RESTORED ' <<<"$RESTORED" && [ "$STATE" = "Running" ] && grep -q '^WATCH_OK' "$WATCH_OUT"; then
    echo "↩️  已自动退回上一版 ${PREV_VER}，退回后 60 秒没有重启。这次部署失败，没有发到 COS。"
    exit 12
  fi
  echo "❌❌❌ 退回上一版后也没稳住——中继现在可能是坏的，必须立刻有人处理。"
  exit 13
fi
# <<< deploy watch: watch
fi
# >>> smoke gate
# The smoke runs right after the watch, **before** COS gets this version and before the
# notes stamp: until 2026-10-13 it ran after publish-cos.py, so a version whose code did
# not import stayed live and was already the newest on COS, with no way back (only a
# watch failure had one). A failed smoke now takes the watch's way back: the previous
# version again, restarted, watched 60 s (exit 7; 13 when that does not hold either).
# What the way back does not undo: for the installed relay, a runtime swap (runtime-done
# has dropped the staged runtime whose python.exe runtime-back runs on; python.prev stays
# for a hand restore) and the watchdog service's file (5.3, outside the version folders).
smoke_way_back() {
  if [ "$LAYOUT" = pkg ]; then
    [ "$RUNTIME_TOUCHED" = 1 ] && echo "    运行环境这次换过，不跟着退（旧的留在 runtime\\python.prev，要退得手动）"
    echo "▶ 自动退回上一版 ${PREV}（current.txt 改回去，新文件夹留着查）"
    BACK=$(pkg_py "$PKG_DEPLOY" back "$APP_WIN" "$PREV" || true)
    printf '%s\n' "$BACK" | tail -2 | sed 's/^/    /'
    if [ "$APPFILES_SWAPPED" = 1 ]; then
      pkg_py "$PKG_DEPLOY" appfiles-back "$APP_WIN" | tail -1 | sed 's/^/    /' || true
    fi
    pkg_restart
    echo "    退回后：中继 ${STATE:-未知}，current.txt $CURRENT"
    pkg_py "$WATCH_PY" watch 'C:\ProgramData\ark-relay\relay.log' "$T0" 60 rollback "$PREV" --pkg \
      | tee "$WATCH_OUT" | sed 's/^/    /' || true
    [ "$CURRENT" = "$PREV" ] && [ "$STATE" = "Running" ] && grep -q '^WATCH_OK' "$WATCH_OUT"
    return
  fi
  echo "▶ 自动退回上一版 $PREV_VER"
  RESTORED=$(ssh "${SSH_OPTS[@]}" "$USER_AT" \
    "\"$PY\" -X utf8 $WATCH_PY restore ${REMOTE_DIR//\//\\} $BACKUP_DIR" 2>&1 | tr -d '\r' || true)
  printf '%s\n' "$RESTORED" | tail -3 | sed 's/^/    /'
  restart_service
  echo "    退回后服务状态：${STATE:-未知}"
  ssh "${SSH_OPTS[@]}" "$USER_AT" \
    "\"$PY\" -X utf8 $WATCH_PY watch C:\\ProgramData\\ark-relay\\relay.log \"$T0\" 60 rollback $PREV_VER" 2>&1 \
    | tr -d '\r' | tee "$WATCH_OUT" | sed 's/^/    /' || true
  grep -q '^RESTORED ' <<<"$RESTORED" && [ "$STATE" = "Running" ] && grep -q '^WATCH_OK' "$WATCH_OUT"
}
# 「部署完成」这四个字只能在冒烟过了之后打印（用户 2026-09-06 的死命令）。
# 哈希对得上只证明**字节到了**，不证明**代码跑得起来**：一个坏 import、
# 一个模块级常量写错、一处只有机器那版 Python 3.14 才报的语法警告——
# 三种都能通过哈希核对，然后在第一次 tick 才炸，而服务全程显示 RUNNING。
echo "▶ 5.5/5 冒烟（机器上导入全部模块、读状态表、读启动后的日志）"
scp -q "${SSH_OPTS[@]}" "$HERE/../scripts/windows/smoke.py" \
  "${USER_AT}:C:/Users/Administrator/ark-smoke.py"
CHANGED_CSV=$(printf '%s\n' $CHANGED | paste -sd, - 2>/dev/null || true)
[ -z "$SMOKE_ARGS" ] && SMOKE_ARGS="--changed=$CHANGED_CSV"
SMOKE=$(ssh "${SSH_OPTS[@]}" "$USER_AT" \
  "$SMOKE_PY -X utf8 C:\\Users\\Administrator\\ark-smoke.py $SMOKE_ARGS" 2>&1 | tr -d '\r')
ssh "${SSH_OPTS[@]}" "$USER_AT" "del C:\\Users\\Administrator\\ark-smoke.py" >/dev/null 2>&1 || true
sed 's/^/    /' <<<"$SMOKE"
if ! grep -q '^SMOKE_OK$' <<<"$SMOKE"; then
  echo
  echo "❌❌ 冒烟没过——文件到了、服务也 RUNNING，但代码跑不起来（原因见上面几行）。"
  if smoke_way_back; then
    echo "↩️  已自动退回上一版，退回后 60 秒没有重启。这次部署失败，没有发到 COS。"
    exit 7
  fi
  echo "❌❌❌ 退回上一版后也没稳住——中继现在可能是坏的，必须立刻有人处理。"
  exit 13
fi
# <<< smoke gate
printf '%s' "$NOTES_SHA" > "$NOTES_STAMP"
if [ -n "${VER:-}" ] && [ -f "$HERE/../scripts/mac/lib/shutdown_guard.py" ]; then
  "$RELAY_PY" -B -c "import sys; sys.path.insert(0, sys.argv[1]); import shutdown_guard as sg; sg.reconcile_pending_file(sg._ver_int(sys.argv[2]))" \
    "$HERE/../scripts/mac/lib" "$VER" || echo "⚠️ 核销待实装记录失败，请核查" >&2
fi

# COS goes up **before** the notes are cleared. publish-cos.py zips the files as
# they are on disk, and the machine drops the whole bundle when one file is off
# by a byte. Until 2026-09-29 this ran at the very end, after `: > "$NOTES"`, so
# every bundle carried an empty RELEASE-NOTES.md under the filled file's hash
# (v20260929013233 on COS: 0 bytes). Invisible while the machine gets the code
# over ssh right here; fatal for one that was off and has to fetch it.
# Since 2026-09-18 the COS bucket is the only door the machine uses at boot
# (the GitHub doors are off unless the machine's .env switches them on, see
# docs/OPERATIONS.md). The machine already has this code over ssh, so a failed
# publish does not undo the deploy - but it does mean the next self-update
# (a version pushed while the machine is off) has nothing to read.
COS_OK=1
ARK_FROM_DEPLOY_RELAY=1 "$MAC_PY" "$HERE/../scripts/mac/publish-cos.py" || {
  COS_OK=0
  echo "  ✋ COS 没推上：机器已跑新版，已保留更新说明未清，网稳后直接重跑 scripts/mac/publish-cos.py 补发" >&2
}

# 说明已经推上去也播报过了，**本地清零**。
# 用户 2026-08-26：「每次更新中继的时候把通知更新内容清零并且要求填写更新内容」。
# 清零之后，上面那道「文件为空就拒绝部署」的闸自然会逼下一次写新的——
# 比对哈希更彻底：哈希闸只防「一字不差」，清零连「改一个字蒙混」都防住了，
# 因为你面对的是一张白纸，只能从头写这次干了什么。
# The notes as deployed are kept for the manifest commit below: the tag must name a
# tree whose RELEASE-NOTES.md matches the manifest's hash (audit s25, 10-13).
DEPLOYED_NOTES=$(mktemp)
cp "$NOTES" "$DEPLOYED_NOTES"
if [ "$COS_OK" = 1 ]; then
  : > "$NOTES"
fi
# 补丁贴不上／叠了两层，是**静默失败**：服务照样 RUNNING、部署照样成功，
# 只有启动日志里那一行会说。2026-09-01 我 grep 部署输出时只筛了
# 「部署完成/❌」，把「贴不上了」漏了过去，机器上空转了 95 分钟我却
# 以为新补丁在跑。所以这里单独挑出来，用醒目的记号，漏不掉。
# ark.notify lines quote the release notes, whose wording is free (2026-10-03 a note
# saying COS 「写不进时只记一行日志」 stopped a good deploy here), so they are skipped.
PATCH_TROUBLE=$(printf '%s' "$LOGB64" | base64 -d 2>/dev/null \
  | grep -v 'ark\.notify' | grep -E '贴不上|叠了|写不进|没能检查' || true)
if [ -n "$PATCH_TROUBLE" ]; then
  echo
  echo "❌❌ 补丁没贴上——服务是起来了，但它跑的不是你以为的那份代码："
  printf '%s\n' "$PATCH_TROUBLE" | sed 's/^/      /'
  echo "      （先修补丁，别拿这次部署当数）"
  exit 3
fi

# ── 5.75 gate: after deploy, wait for the boot batch judged and group pushes 0 (E2, the other of the two hard gates the user added 2026-10-06) ──
# The words 部署完成 may print only once machinecheck.json shows this boot batch
# (event "boot") judged at least once and the group push count stayed 0 through
# that window. A push prints red and exits non-zero. The machine being off (ssh
# unreachable) is not a failure: it records 机器关着，改在下次开机后核 instead.
# How the bar lands: deploy step 4.5 has stamped code-version as $VER, and after
# the restart both the boot checks and the alert copy (state/alerts/<day>.jsonl)
# carry that version, so "this deploy" == version == $VER.
echo "▶ 5.75/5 部署后核对（默认走 5.2 稳住看护 + 5.5 实机冒烟，跳过 180 秒干等；需全套加 --full）"
E2_OK=0
if [ "$FULL_TESTS" != 1 ]; then
  E2_OK=1
  echo "    已跳过 180 秒 machinecheck_wait 干等（服务稳住 + 实机冒烟已通过）"
elif ! scp -q "${SSH_OPTS[@]}" "$HERE/../scripts/windows/machinecheck_wait.py" \
       "${USER_AT}:C:/Users/Administrator/ark-mcwait.py" 2>/dev/null \
   || ! scp -q "${SSH_OPTS[@]}" "$HERE/../docs/NOTIFICATIONS.md" \
       "${USER_AT}:C:/Users/Administrator/ark-mcwait-notifications.md" 2>/dev/null; then
  echo "    ⚠️ 机器关着，改在下次开机后核（E2 跳过，不算失败）"
else
  MCWAIT_RC=0
  MCWAIT=$(ssh "${SSH_OPTS[@]}" "$USER_AT" \
        "$SMOKE_PY -X utf8 C:\\Users\\Administrator\\ark-mcwait.py $MC_STATE_ARG $VER 180 C:\\Users\\Administrator\\ark-mcwait-notifications.md" \
        2>&1 | tr -d '\r') || MCWAIT_RC=$?
  ssh "${SSH_OPTS[@]}" "$USER_AT" "del C:\\Users\\Administrator\\ark-mcwait.py C:\\Users\\Administrator\\ark-mcwait-notifications.md" >/dev/null 2>&1 || true
  case "$MCWAIT_RC" in
    0)
      E2_OK=1
      printf '%s\n' "$MCWAIT" | sed 's/^/    /'
      echo "    ✅ E2：开机核对已判过、这段时间群推送 0"
      ;;
    1|2)
      echo "❌❌ 部署后核对没过，见上："
      printf '%s\n' "$MCWAIT" | sed 's/^/    /'
      echo "     代码已经在机器上，但这次不算「部署完成」——先处理上面的报警。"
      exit 11
      ;;
    *)
      echo "    ⚠️ 机器连不上，改在下次开机后核（E2 跳过，不算失败）"
      ;;
  esac
fi

# The watchdog step failed: the relay is live and on COS, the manifest still goes to
# GitHub below, but this is not a finished deploy (exit 14 at the very end).
if [ -n "$WATCHDOG_FAIL_WHY" ]; then
  echo "❌❌ 中继已上线、冒烟已过，但$WATCHDOG_FAIL_WHY"
  echo "     这次不算「部署完成」：看门服务那一步要有人处理（下面照常完成本地 manifest 提交与标签）"
else
  echo "✅ 部署完成：文件哈希已核对，服务已确认 RUNNING，机器上冒烟已通过"
fi
lap
printf "⏱  全程 %d 秒\n" "$((SECONDS-_T0))"
if [ "$COS_OK" = 1 ]; then
  echo "   （relay/RELEASE-NOTES.md 已清空——下次部署前必须写清楚这次改了什么）"
else
  echo "   （COS 未推上，已保留 relay/RELEASE-NOTES.md——网稳后重跑 scripts/mac/publish-cos.py 补发）"
fi

# 把这次部署的 manifest 推上 GitHub。**不推的话自更新永远用不成**：
# 部署会把 manifest.json 的 version 改成这一刻的时间戳，但那是本地改动；
# GitHub 上还是旧版本号，自更新一比「清单比本机旧」就拒绝更新——
# 它是对的，只是永远等不到新清单。2026-08-30 查了半天 CDN 缓存，
# 真因在这里：不是缓存没刷新，是根本没推上去。
# RELEASE-NOTES.md 也一起提交：它刚被这次部署清空了，是被跟踪文件。
# 2026-09-08 之前脚本不管它，于是每次部署我都得手工再补一个「部署后清空 RELEASE-NOTES」
# 提交——历史里因此有一串一模一样的标题，而且忘了补的那几次工作树一直是脏的，
# git status 就不能再用来判断「我有没有没提交的活」。
if git -C "$HERE/.." diff --quiet -- relay/manifest.json relay/RELEASE-NOTES.md; then
  echo "▶ manifest 没变化，不用推"
else
  # 这三步任何一步失败都必须出声并以非零退出。原来 add/commit 都吞掉了错误，
  # 只有 push 失败会报——于是「仓库有冲突残留 / index.lock 还在 / 磁盘满」这些
  # 情况下屏幕上是绿的 ✅，GitHub 上却是旧清单，自更新永远拿不到新代码。
  # 那正是第 328 行注释里写的那个坑，当时只修了一半。
  # 机器侧此刻已经部署好了，所以这里非零退出的语义是：「机器好了，仓库没同步，
  # 自更新用不了，去手工处理」。
  # Two commits. The first holds the manifest with RELEASE-NOTES.md as deployed (the
  # blob staged from DEPLOYED_NOTES, whatever the working tree now says), and the tag
  # goes on it: the machine's GitHub fallback fetches every file at the tag and drops
  # the bundle when one hash is off, and until 10-13 the tag sat on a commit whose
  # notes were already emptied (audit s25). The second commit empties the notes.
  NOTES_BLOB=$(git -C "$HERE/.." hash-object -w "$DEPLOYED_NOTES") || NOTES_BLOB=""
  if [ -z "$NOTES_BLOB" ] \
     || ! git -C "$HERE/.." update-index --cacheinfo "100644,$NOTES_BLOB,relay/RELEASE-NOTES.md" \
     || ! git -C "$HERE/.." add relay/manifest.json relay/state/last-deployed-notes.sha1; then
    echo "✋ git add 失败：manifest 没能提交，自更新会一直看到旧清单" >&2
    exit 9
  fi
  # The manifest's own version, so the commit, its tag (relay-<version>) and what the
  # machine logs (v<version>) name the same deploy: until 10-13 this was the clock at
  # commit time, and "deploy: manifest 20261013135614" next to tag relay-20261013135308
  # read as a second deploy three minutes after the first.
  STAMP=$("$MAC_PY" -c "import json;print(json.load(open('manifest.json'))['version'])")
  if ! git -C "$HERE/.." commit -q -m "deploy: manifest $STAMP"; then
    echo "✋ git commit 失败：manifest 没能提交，自更新会一直看到旧清单" >&2
    exit 9
  fi
  # The manifest names its own tag (`ref`, written by make-manifest.py); the machine
  # fetches the files at that tag when it falls back to GitHub, because a tag never
  # moves and so no mirror can serve a stale copy - `@main` on jsDelivr is cached
  # for 12 hours and its purge is only promised for semver releases (2026-09-18
  # evening: two mirrors still served the previous RELEASE-NOTES.md eight hours
  # after the push and the purge, and the update lost the boot window). The tag
  # goes up in the same push as the commit so the manifest is never visible
  # without it.
  REF=$("$MAC_PY" -c "import json;print(json.load(open('manifest.json')).get('ref',''))")
  if [ -n "$REF" ] && ! git -C "$HERE/.." tag "$REF" HEAD; then
    echo "✋ 打标签 $REF 失败：清单说文件在这个标签下，机器会拿不到" >&2
    exit 9
  fi
  if [ "$COS_OK" = 1 ]; then
    if ! git -C "$HERE/.." add relay/RELEASE-NOTES.md \
       || { ! git -C "$HERE/.." diff --cached --quiet -- relay/RELEASE-NOTES.md \
            && ! git -C "$HERE/.." commit -q -m "deploy: clear release notes after $STAMP"; }; then
      echo "✋ 清空更新说明没能提交：工作区里留着空的 RELEASE-NOTES.md，手动提交它" >&2
      exit 9
    fi
  fi
  # Pushed to main by name, not as `HEAD`: from a worktree branch `HEAD` went to
  # a same-named branch on origin, so on 2026-09-25 two deploy commits (manifest
  # version, cleared RELEASE-NOTES) never reached main and the next deployer
  # found stale release notes there. Fast-forward only: if main has moved past
  # this commit the push fails loudly below.
  if git -C "$HERE/.." push -q origin HEAD:refs/heads/main ${REF:+"refs/tags/$REF"}; then
    echo "▶ manifest 已推上 GitHub${REF:+（标签 ${REF} 一起）}，自更新下次开机就能看到"
    # 顺手清 jsDelivr：不清的话各扇门要到十几小时后才发新清单，自更新在那之前
    # 看到的是旧版本号，什么都不做也什么都不说。机器此刻已经部署好了，所以清缓存
    # 失败只是「自更新这条后路暂时不通」，不该让整个部署判失败。
    "$MAC_PY" "$HERE/../scripts/mac/purge-cdn.py" --no-wait || echo "⚠️ CDN 没清干净，自更新这条后路要等缓存自然过期" >&2
  else
    echo "✋ manifest 提交了但推送失败——自更新会一直看到旧清单，请手动 push" >&2
    exit 9
  fi
fi

# Main has moved; move the shared top-level checkout along with it (fast-forward only,
# and only when clean). On 10-11 it was 359 commits behind and its estop.sh did not know
# the installed relay, because no step ever did this.
"$HERE/../scripts/mac/lib/ff-toplevel.sh" "$HERE/.." || true

VERIFY_PY="${ARK_VERIFY_PY:-$HOME/Money/styl-work/remote-ref/tools/verify.py}"
if [ "$E2_OK" = 1 ] && [ -z "$WATCHDOG_FAIL_WHY" ] && [ -f "$VERIFY_PY" ]; then
  "$RELAY_PY" "$VERIFY_PY" release-if-clear || echo "⚠️ 自动释放留机锁未完成，请核查" >&2
fi

if [ -n "$WATCHDOG_FAIL_WHY" ]; then
  echo "❌❌ 再说一遍：$WATCHDOG_FAIL_WHY" >&2
  exit 14
fi
