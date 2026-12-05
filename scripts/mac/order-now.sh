#!/usr/bin/env bash
# Send one command to the running relay right now, the way the phone page does
# (ntfy live channel). `order.sh` writes the repo inbox, which the relay reads
# only at boot, before shutdown and on retry - so it is the "machine is off"
# path. This is the "machine is on" path.
#
#     scripts/mac/order-now.sh '{"action":"tacet_shots","on":false}'
#
# Topic and PIN come from the Mac's ~/.config/ark/push.env (ARK_PHONE_TOPIC /
# ARK_PHONE_PIN; index: ~/.config/ark/密钥总表.md) - the same pair the relay
# reads from its own .env on the machine. They never live in this repo, and the
# machine does not have to be on to read them. Verify the result in relay.log
# (「📱 手机指令 …」) - this script only proves ntfy accepted the message.
set -euo pipefail
export PATH="${PATH}:/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin"
MAC_PY="${MAC_PY:-/opt/homebrew/bin/python3}"
if [ ! -x "$MAC_PY" ]; then
  echo "order-now: 找不到最新版 Homebrew Python（${MAC_PY}），拒绝回退系统旧版" >&2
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
NO_ABORT=0
if [ "${1:-}" = "--no-abort" ]; then
  NO_ABORT=1
  shift
fi
BODY="${1:?用法: order-now.sh [--no-abort] '{\"action\":...}'}"
"$MAC_PY" - "$BODY" <<'PY' || exit 1
import json, math, sys

def _no_nan(tok):
    raise ValueError(f"非有限数字 {tok}")

def _finite_float(tok):
    val = float(tok)
    if not math.isfinite(val):
        raise ValueError(f"超出范围的数字 {tok}")
    return val

def _assert_finite(obj):
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, float) and not math.isfinite(cur):
            raise ValueError(f"非有限数字 {cur}")
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)

try:
    obj = json.loads(sys.argv[1], parse_constant=_no_nan, parse_float=_finite_float)
    _assert_finite(obj)
except ValueError:
    sys.exit("✗ 指令内容不合法（格式错误或包含无效、超出范围的数字），已拒绝发送")
if not isinstance(obj, dict):
    sys.exit("✗ 指令正文必须是键值对格式的对象")
PY
# A changing order without "confirmed": true is refused by the relay (commands.py, gate 2),
# and that refusal goes to the group as 「📱 配置没改成」: on 10-10 04:16:12 a set_master sent
# from here without it did exactly that. Refuse it here, before anything is sent. The list
# of changing actions is the relay's own (MUTATING), not a copy.
RELAY_DIR="$(cd "$(dirname "$0")/../../relay" && pwd)"
# MUTATING is read straight out of commands.py (a literal set), not imported: importing the relay
# package drags in its own dependencies (ruamel.yaml since 12-05), which the Mac's plain python3 does
# not have, and the gate then died on an ImportError before any order could go out. Not found = refuse.
"$MAC_PY" - "$BODY" "$RELAY_DIR/ark_relay/features/commands.py" <<'PY' || exit 1
import ast, json, math, sys
try:
    _tree = ast.parse(open(sys.argv[2], encoding="utf-8").read())
    MUTATING = next(ast.literal_eval(n.value) for n in _tree.body if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "MUTATING" for t in n.targets))
except (OSError, SyntaxError, ValueError, StopIteration) as exc:
    sys.exit(f"✗ 读不出中继 commands.py 里的 MUTATING（{type(exc).__name__}: {exc}），不知道哪些指令要 confirmed，不发")

def _no_nan(tok):
    raise ValueError(f"非有限数字 {tok}")

def _finite_float(tok):
    val = float(tok)
    if not math.isfinite(val):
        raise ValueError(f"超出范围的数字 {tok}")
    return val

b = json.loads(sys.argv[1], parse_constant=_no_nan, parse_float=_finite_float)
if b.get("action") in MUTATING and not b.get("confirmed"):
    sys.exit(f'✗ {b["action"]} changes something and needs "confirmed": true; without it the relay '
             'refuses it and pushes 「📱 配置没改成」 to the group. Not sent.')
PY
ENV="$HOME/.config/ark/push.env"
TOPIC="$(sed -n 's/^ARK_PHONE_TOPIC=//p' "$ENV" 2>/dev/null | tail -1 | tr -d '\r')"
PIN="$(sed -n 's/^ARK_PHONE_PIN=//p' "$ENV" 2>/dev/null | tail -1 | tr -d '\r')"
[[ -n "$TOPIC" && -n "$PIN" ]] || { echo "✗ $ENV 里没有 ARK_PHONE_TOPIC / ARK_PHONE_PIN——按 ~/.config/ark/密钥总表.md 补上" >&2; exit 1; }
DIAG_BUCKET="${ARK_COS_DIAG_BUCKET:-}"
if [ -z "$DIAG_BUCKET" ]; then
  DIAG_BUCKET="$(sed -n 's/^ARK_COS_DIAG_BUCKET=//p' "$ENV" 2>/dev/null | tail -1 | tr -d '\r')"
fi
if [ -z "$DIAG_BUCKET" ]; then
  DIAG_BUCKET="$(sed -n 's/^COS_DIAG_BUCKET=//p' "$ENV" 2>/dev/null | tail -1 | tr -d '\r')"
fi
DIAG_BUCKET="${DIAG_BUCKET:-ark-diag-1315873325}"
COS_REGION_VAL="${COS_REGION:-${ARK_COS_REGION:-}}"
if [ -z "$COS_REGION_VAL" ]; then
  COS_REGION_VAL="$(sed -n 's/^COS_REGION=//p' "$ENV" 2>/dev/null | tail -1 | tr -d '\r')"
fi
COS_REGION_VAL="${COS_REGION_VAL:-ap-shanghai}"
NTFY_BASE="${ARK_NTFY_BASE:-https://ntfy.sh}"
COS_BASE="${ARK_CMD_COS_BASE:-https://${DIAG_BUCKET}.cos.${COS_REGION_VAL}.myqcloud.com}"

# 按 BLOCKER-02 协议生成唯一 cmd_id（<13位毫秒>-<8位小写hex>）与字节一致的信封，并并行双写 ntfy + COS 匿名只写桶（D213 零加密）。
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
META_OUT="$("$MAC_PY" - "$PIN" "$BODY" "$TMP_DIR/msg.json" <<'PY'
import json, math, sys, time, uuid
from pathlib import Path

def _no_nan(tok):
    raise ValueError(f"非有限数字 {tok}")

def _finite_float(tok):
    val = float(tok)
    if not math.isfinite(val):
        raise ValueError(f"超出范围的数字 {tok}")
    return val

ts_ms = time.time_ns() // 1_000_000
ts = ts_ms // 1000
cmd_id = f"{ts_ms}-{uuid.uuid4().hex[:8]}"
try:
    body_obj = json.loads(sys.argv[2], parse_constant=_no_nan, parse_float=_finite_float)
    env = {
        "v": 1,
        "kind": "cmd",
        "pin": sys.argv[1],
        "ts": ts,
        "cmd_id": cmd_id,
        "body": body_obj,
    }
    raw = json.dumps(env, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
except ValueError:
    sys.exit("✗ 指令内容不合法（格式错误或包含无效、超出范围的数字），已拒绝发送")
Path(sys.argv[3]).write_bytes(raw)
print(f"{ts} {cmd_id} cmd/{ts}-{cmd_id}.json")
PY
)"
read -r _TS CMD_ID COS_KEY <<< "$META_OUT"
unset _TS

(
  c="$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' \
    -X POST --data-binary @"$TMP_DIR/msg.json" \
    "${NTFY_BASE%/}/${TOPIC}" || true)"
  printf '%s' "${c:-000}" > "$TMP_DIR/ntfy.code"
) &
PID_NTFY=$!

(
  c="$(curl -s --max-time 10 -o "$TMP_DIR/cos.body" -w '%{http_code}' \
    -X PUT \
    -H "Content-Type: application/json" \
    -H "x-cos-forbid-overwrite: true" \
    --data-binary @"$TMP_DIR/msg.json" \
    "${COS_BASE%/}/${COS_KEY}" || true)"
  printf '%s' "${c:-000}" > "$TMP_DIR/cos.code"
) &
PID_COS=$!

wait "$PID_NTFY" || true
wait "$PID_COS" || true
ntfy_code="$(cat "$TMP_DIR/ntfy.code" 2>/dev/null || echo 000)"
cos_code="$(cat "$TMP_DIR/cos.code" 2>/dev/null || echo 000)"

ntfy_ok=0
if [[ "$ntfy_code" =~ ^2[0-9][0-9]$ ]]; then
  ntfy_ok=1
fi
cos_ok=0
if [[ "$cos_code" =~ ^2[0-9][0-9]$ ]]; then
  cos_ok=1
elif [ "$cos_code" = "409" ]; then
  # 严格校验 409 响应体：使用标准库 ElementTree 只认根 <Error> 下唯一顶层直属子元素 <Code>（或顶层 JSON code/Code），拒绝内嵌假码、OperationAborted/PathConflict 与空响应体
  if "$MAC_PY" - "$TMP_DIR/cos.body" <<'PY'
import json, sys
import xml.etree.ElementTree as ET
from pathlib import Path

CODES = {"FileAlreadyExists", "ObjectAlreadyExists", "KeyAlreadyExists", "ForbidOverwrite"}
p = Path(sys.argv[1])
raw = p.read_bytes().decode("utf-8-sig", "replace").strip() if p.is_file() else ""
ok = False
if raw:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        root = None
    if root is not None:
        if root.tag == "Error":
            codes = [child for child in root if child.tag == "Code"]
            if len(codes) == 1 and len(codes[0]) == 0:
                ok = (codes[0].text or "").strip() in CODES
    else:
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            code = obj.get("code") if isinstance(obj.get("code"), str) else obj.get("Code")
            ok = isinstance(code, str) and code.strip() in CODES
sys.exit(0 if ok else 1)
PY
  then
    cos_ok=1
  fi
fi

if [ "$ntfy_ok" = 0 ] && [ "$cos_ok" = 0 ]; then
  echo "✗ 双通道均失败（ntfy ${ntfy_code}，COS ${cos_code}，cmd_id ${CMD_ID}）" >&2
  exit 1
fi
if [ "$ntfy_ok" = 1 ] && [ "$cos_ok" = 1 ]; then
  echo "▶ 已双写发到机器（ntfy ${ntfy_code} + COS ${cos_code}，cmd_id ${CMD_ID}）：$BODY —— 去 relay.log 看「📱 手机指令」"
elif [ "$ntfy_ok" = 1 ]; then
  echo "▶ 已发到机器（ntfy ${ntfy_code}，COS 写失败 ${cos_code}，cmd_id ${CMD_ID}）：$BODY —— 去 relay.log 看「📱 手机指令」"
else
  echo "▶ 已发到机器（经云端 COS 补收 ${cos_code}，ntfy 回 ${ntfy_code}，cmd_id ${CMD_ID}）：$BODY —— 去 relay.log 看「📱 手机指令」"
fi

if [ "$NO_ABORT" = 1 ]; then
  exit 0
fi

# 「下次跑完不关机」 / 「故障留机锁开启」 must also stop a power-off that has already begun.
abort_wait="$("$MAC_PY" -c 'import json,sys; b=json.loads(sys.argv[1]); a=b.get("action"); print("8" if a=="skip_shutdown" and not b.get("off") and b.get("on") is not False else ("5" if a=="alarm_hold" and b.get("on") and not b.get("off") else ""))' "$BODY")"
if [ -n "$abort_wait" ]; then
  sleep "$abort_wait"
  # shellcheck disable=SC2016
  out="$("$(dirname "$0")/winps.sh" 'shutdown /a 2>$null; "exit=$LASTEXITCODE"' 2>&1 | tr -d '\r' | grep -o 'exit=[0-9]*' | tail -1)"
  case "$out" in
    exit=0)    echo "▶ 机器正在关机倒数，已当场叫停（shutdown /a）" ;;
    exit=1116) echo "▶ 机器没有在关机，不用叫停" ;;
    *)         echo "✗ 叫停关机没拿到结果（${out:-机器没回}）——马上用 winps.sh 看机器还在不在" >&2; exit 1 ;;
  esac
fi
