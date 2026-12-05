#!/usr/bin/env bash
# 给机器下一条命令行指令（走仓库里的 queue/config.json 信箱），一条命令走完全程。
#
#   scripts/mac/order.sh '{"action":"debug_mode"}'             # on until ten minutes before the next boot
#   scripts/mac/order-now.sh '{"action":"debug_mode","off":true}' # off by hand as soon as the work is done
#   (there is no "minutes": the relay reads only "cycles" and "off" - commands.py debug_mode)
#   scripts/mac/order.sh --clear                 # 清空信箱（做完就该清）
#   scripts/mac/order.sh --show                  # 看信箱现在是什么
#
# 为什么要有它（2026-09-08 审出来的两个坑，都不出声）：
#
#  1. **忘了清 CDN**。中继取这个文件走 jsDelivr，缓存不清就一直发旧的那份，
#     指令根本到不了机器，而屏幕上、GitHub 上看着都是对的。
#     purge-cdn.py 早就写好了，只是"记得跑"从来不是个可靠的机制。
#  2. **忘了删上一条**。中继按"版本号严格变大"**整批重放** commands，
#     上一条留在里面，下次为了改别的抬版本号时它会跟着再执行一遍。
#     2026-09-08 之前那里就躺着 08-23 的 debug_mode，谁改一次配置机器就白开一夜。
#
# 所以这个脚本：校验 action 在白名单里 → 覆盖式写入（不追加）→ 抬版本号 →
# 提交推送 → 清 CDN 并**等到各扇门真的发出新版本**才算完。
#
# Since 2026-10-07 the same file also goes to the COS bucket (relay/queue/config.json),
# which the relay asks first (relay/ark_relay/features/phone.py). jsDelivr caches a branch file
# for up to 12 hours ("Branches - 12 hours.", https://github.com/jsdelivr/jsdelivr#caching);
# COS has no cache. GitHub stays the record and the fallback door, so COS is written
# only after the push went through, and a failed COS write ends the script non-zero.
set -euo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
MAC_PY="${MAC_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$MAC_PY" ]; then
  echo "order: 找不到最新版 Homebrew Python（${MAC_PY}），拒绝回退系统旧版" >&2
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
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$HERE/../.."
BOX="$REPO/queue/config.json"

usage() { sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
[ $# -ge 1 ] || usage

case "${1:-}" in
  --show) "$MAC_PY" -c "import json,sys;print(json.dumps(json.load(open(sys.argv[1])),ensure_ascii=False,indent=2))" "$BOX"; exit 0 ;;
  --clear) BODY='[]' ;;
  -h|--help) usage ;;
  *) BODY="$1" ;;
esac

# The relay reads the inbox from main only. 2026-10-10 03:0x a --clear run from a
# worktree on another branch pushed the inbox commit to that branch (`push origin
# HEAD`), so main never got it. Write only on top of origin/main itself and push
# to main: a checkout with commits of its own would carry them along, so it stops
# here before anything is written.
git -C "$REPO" fetch -q origin main
HEAD_SHA="$(git -C "$REPO" rev-parse HEAD)"
MAIN_SHA="$(git -C "$REPO" rev-parse origin/main)"
if [ "$HEAD_SHA" != "$MAIN_SHA" ]; then
  echo "✋ this checkout is not at origin/main (HEAD ${HEAD_SHA:0:8}, origin/main ${MAIN_SHA:0:8}); the inbox goes to main only, nothing written." >&2
  echo "   run it from a checkout of origin/main: git worktree add --detach .claude/worktrees/<name> origin/main" >&2
  exit 1
fi

"$MAC_PY" - "$BOX" "$BODY" <<'PY'
import json, re, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
box, body = sys.argv[1], sys.argv[2]

# Read the relay's own whitelist rather than keeping a second copy. The copy that
# used to live here drifted the moment a command was added: on 2026-09-09 the new
# echo_farm was refused by this script while the machine accepted it perfectly well.
# `python3 -` has no __file__, so the repo root comes from the inbox path itself
# ($REPO/queue/config.json).
# Read out of commands.py as literals, not imported: importing the relay package drags in its own
# dependencies (ruamel.yaml since 12-05), which the Mac's plain python3 does not have.
import ast  # noqa: E402


def _consts(path):
    vals = {}
    for n in ast.parse(Path(path).read_text(encoding="utf-8")).body:
        if not (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)):
            continue
        try:
            vals[n.targets[0].id] = ast.literal_eval(n.value)
        except ValueError:
            v = n.value          # ALLOWED = REVERSIBLE | MUTATING
            if (isinstance(v, ast.BinOp) and isinstance(v.op, ast.BitOr)
                    and all(isinstance(x, ast.Name) and x.id in vals for x in (v.left, v.right))):
                vals[n.targets[0].id] = vals[v.left.id] | vals[v.right.id]
    return vals


try:
    ALLOWED = _consts(Path(box).resolve().parents[1] / "relay" / "ark_relay" / "features" / "commands.py")["ALLOWED"]
except (OSError, SyntaxError, KeyError) as exc:
    sys.exit(f"✋ 读不出中继 commands.py 里的白名单 ALLOWED（{type(exc).__name__}: {exc}），不写")

cmds = json.loads(body)
if isinstance(cmds, dict):
    cmds = [cmds]
for c in cmds:
    a = c.get("action")
    if a not in ALLOWED:
        sys.exit(f"✋ action「{a}」不在白名单里。可用：{'、'.join(sorted(ALLOWED))}")

cur = json.loads(open(box, encoding="utf-8").read())
# 版本号按服务器时间的 YYYYMMDDnn，比当前大就行
today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
n = int(cur.get("version", 0))
ver = max(int(today + "01"), n + 1)

# What the push says. Action ids are for the program; the user reads Chinese.
ZH = {"set_master": "改脚本自己的设置", "set_config": "改设置", "debug_mode": "调试模式",
      "alarm_hold": "故障留机锁",
      "skip_shutdown": "下次跑完不关机", "run_now": "现在跑一趟", "skip_today": "跳过一趟",
      "weekly_boss": "改打第几个周本", "estop": "停止一切",
      "echo_farm": "开始刷 4C 声骸", "echo_farm_stop": "刷声骸收工",
      "echo_farm_until": "改刷声骸的收工时刻", "monthcard": "登记月卡"}
label = "空（安全状态）" if not cmds else "、".join(ZH.get(c["action"], c["action"]) for c in cmds)
out = {
    "version": ver,
    "name": label,
    # The note is the body of the push the user gets. It used to carry over the
    # previous file's note, which since 09-08 was a paragraph of guidance written
    # for me - and he received it as a notification. One plain sentence instead.
    "note": f"从电脑发来的指令：{label}",
    "commands": cmds,           # 覆盖，不追加——旧指令绝不留下
}
open(box, "w", encoding="utf-8").write(
    json.dumps(out, ensure_ascii=False, indent=2) + "\n")
print(f"▶ 信箱已写：v{ver}，{len(cmds)} 条指令")
PY

git -C "$REPO" add queue/config.json
if git -C "$REPO" diff --cached --quiet -- queue/config.json; then
  echo "▶ 信箱内容没变，不用推"
  exit 0
fi
# Only the inbox file goes into the commit, whatever else is staged in this checkout.
git -C "$REPO" commit -q -m "信箱：$("$MAC_PY" -c "import json;print(json.load(open('$BOX'))['name'])")" -- queue/config.json
git -C "$REPO" push -q origin HEAD:main
echo "▶ 已推上 GitHub"

# The COS door: the same bytes, then read back. Credentials as publish-cos.py reads
# them (COS_* in ~/.config/ark/push.env); the key comes from inbox.py, so the writer
# and the reader cannot drift apart.
COS_OK=1
"$MAC_PY" - "$BOX" <<'PY' || COS_OK=0
import json, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path
box = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(box.parents[1] / "relay"))
import ast  # noqa: E402

from ark_relay.features.evidence import Cos  # noqa: E402
from ark_relay.features.selfupdate import COS_PREFIX  # noqa: E402

# The inbox key is a literal in phone_parts/inbox.py; importing that module drags in ruamel.yaml,
# which the Mac's plain python3 does not have (12-05), so it is read, not imported.
_inbox_src = box.parents[1] / "relay" / "ark_relay" / "features" / "phone_parts" / "inbox.py"
COS_INBOX_KEY = next(ast.literal_eval(n.value) for n in ast.parse(_inbox_src.read_text(encoding="utf-8")).body
                     if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "COS_INBOX_KEY" for t in n.targets))

env = {}
for line in (Path.home() / ".config" / "ark" / "push.env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"')
keys = ("COS_SECRET_ID", "COS_SECRET_KEY", "COS_BUCKET", "COS_REGION")
if missing := [k for k in keys if not env.get(k)]:
    sys.exit(f"~/.config/ark/push.env 缺 {', '.join(missing)}")
cos = Cos(*(env[k] for k in keys), prefix=COS_PREFIX)
full = f"{cos.prefix}/{COS_INBOX_KEY}"
url = f"https://{cos.host}/" + urllib.parse.quote(full, safe="/")
body = box.read_bytes()
want = json.loads(body)["version"]
why = ""
for wait in (3, 10, None):
    # Signed afresh each try, as publish-cos.py does.
    req = urllib.request.Request(url, data=body, method="PUT", headers={
        "Authorization": cos.authorization("PUT", full),
        "Content-Type": "application/json", "Content-Length": str(len(body))})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        get = urllib.request.Request(url, headers={"Authorization": cos.authorization("GET", full)})
        with urllib.request.urlopen(get, timeout=30) as r:
            back = json.loads(r.read()).get("version")
        if back == want:
            print(f"▶ 已写 COS：{full}，回读 v{back}")
            sys.exit(0)
        why = f"回读是 v{back}，不是 v{want}"
    except urllib.error.HTTPError as exc:
        why = f"HTTP {exc.code}：{exc.read()[:300].decode('utf-8', 'replace')}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        why = repr(exc)
    if wait is None:
        break
    print(f"  COS 这次没写上（{why}），{wait} 秒后重试", file=sys.stderr)
    time.sleep(wait)
sys.exit(f"COS 写不上：{why}")
PY

# 清缓存并等到各扇门真的发新版本——不等就等于没推。
"$MAC_PY" "$HERE/purge-cdn.py"

if [ "$COS_OK" != 1 ]; then
  echo "✋ COS 没写上：GitHub 已推，机器只能等 jsDelivr 缓存过期才拿到（最长 12 小时）。重跑本脚本即可（版本号会再抬一位）" >&2
  exit 1
fi
