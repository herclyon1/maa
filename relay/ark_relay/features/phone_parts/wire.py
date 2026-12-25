"""手机通道底层协议层：信封打包/解包（含 cmd_id 跨通道去重）、ntfy 每日配额账本、腾讯云 COS 读写与 cmd/* 离线补收，
配置指令新旧顺序账本（OrderLedger），以及按需心跳（Heartbeat）。

对外全部符号均由 `ark_relay.features.phone` 统一重导出，外部调用方无需改 import。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote as _url_quote

from ark_relay.core import notify as netretry
from ark_relay.core.config import SERVER_TZ

log = logging.getLogger("ark.phone")  # 与 phone.py 共用日志名，查日志不断层

NTFY = "https://ntfy.sh"
# ntfy 服务端默认只缓存 12 小时消息，开机积压补读最多只能拿到这段时间内的指令。
NTFY_CACHE_SEC = 12 * 3600
# ntfy 通道指令允许的最大时效（24 小时），超过直接丢弃。
MAX_AGE = 24 * 3600
# COS 离线指令通道（ark-diag-1315873325/cmd/*）默认使用 7 天有效期，用于持久化配置/排班指令。
COS_CMD_MAX_AGE = 7 * 24 * 3600
# 即时执行类指令（run_now / echo_farm*）在 COS 补收中仅保留 12 小时，
# 与 App 端 StatusCommands.swift「机器 12 小时内没开机就作废」保持一致，防止 3 天前的开跑指令意外触发。
COS_IMMEDIATE_MAX_AGE = 12 * 3600
COS_IMMEDIATE_ACTIONS = frozenset({"run_now", "echo_farm", "echo_farm_until", "echo_farm_stop"})
# 仅实时指令（红按钮 / 刷新 / 在线租约）：开机积压绝不重放，COS 在线兜底补收也仅在短窗口（10 分钟）内有效。
COS_LIVE_MAX_AGE = 10 * 60
COS_LIVE_ONLY_ACTIONS = frozenset({"estop", "refresh", "watch"})
# 离线指令在诊断桶里的固定对象前缀（对应 cmd/<ts>-<cmd_id>.json）。
COS_CMD_PREFIX = "cmd/"
# 在线 ntfy 健康时的低频 COS 安全兜底巡检间隔（秒）：防止手机侧撞 ntfy 42908 仅写 COS 时中继在线期间收不到。
COS_ONLINE_SWEEP_SEC = 60.0
# 仅在 ntfy 断流或限流（429/42908）时启用的低频退避补收间隔（秒）：30s -> 60s -> 120s。
COS_FALLBACK_BACKOFF = (30, 60, 120)
# 单次 COS 离线指令补收的时间上限（秒），防止桶内堆积大量对象时无限阻塞开机或关机。
COS_FETCH_BUDGET_SEC = 15.0
# 单次 COS 读/写/列/删请求的超时上限（秒）。
COS_TIMEOUT = 8
# 手机信箱读到哪一时刻（queues/phone_mark）最多隔这么久写一次盘。
MARK_SAVE_SEC = 600
# 最多保留最近多少段信箱空窗记录（queues/phone_blind）。
BLIND_KEEP = 10
# 最多记住最近多少条已处理指令的去重 ID（queues/phone_seen，优先记 cmd_id，旧消息回退 ntfy id）。
SEEN_KEEP = 2000
_UA = "ark-relay"
# 绑定真实单调时钟，避免测试替换模块级 `time` 为无 monotonic 的假对象时报错。
_monotonic = time.monotonic


def cos_cmd_key(ts: "int | None", cmd_id: "str | None") -> str:
    """按双端协议拼出指令在 COS 桶里的对象键：`cmd/<ts>-<cmd_id>.json`；参数非法或含路径穿越时返回空串。"""
    cid = str(cmd_id or "").strip()
    if not cid or not isinstance(ts, int) or isinstance(ts, bool):
        return ""
    if "/" in cid or "\\" in cid or ".." in cid:
        return ""
    return f"{COS_CMD_PREFIX}{ts}-{cid}.json"


# 严格对齐 BLOCKER-02 协议的真实离线指令键名：cmd/<10位秒>-<13位毫秒>-<8位小写十六进制>.json
_STRICT_COS_KEY_RE = re.compile(r"^cmd/(\d{10})-(\d{13})-[0-9a-f]{8}\.json$")
# 带秒级时间戳前缀的兼容键名（如旧版或测试键 cmd/<秒>-<id>.json）
_TS_PREFIX_COS_KEY_RE = re.compile(r"^cmd/(\d{9,11})-.+\.json$")


def _is_safe_cos_cmd_key(key: str) -> bool:
    """仅接受严格位于 `cmd/` 单层目录下的 `.json` 对象键，拦截 `cmd/../` 等路径穿越键。"""
    if not isinstance(key, str) or not key.startswith(COS_CMD_PREFIX) or not key.endswith(".json"):
        return False
    rel = key[len(COS_CMD_PREFIX):]
    return len(rel) > len(".json") and "/" not in rel and "\\" not in rel and ".." not in rel


def _cos_cmd_key_priority(key: str, now: float) -> "tuple[int, int, str]":
    """给 COS `cmd/*.json` 键排出补收优先级，防止字典序靠前的匿名垃圾键（如 cmd/0...）把真指令挤出时间预算。

    - 第 0 梯队：严格匹配 `<10位秒>-<13位毫秒>-<8位hex>.json` 且时间戳在 7 天有效期内的真实指令键；
    - 第 1 梯队：带秒级时间戳前缀且在 7 天有效期内的兼容指令键；
    - 第 2 梯队：超期或非规范命名的垃圾键（仍在剩余预算内顺手删净，绝不饿死真指令）。
    """
    m = _STRICT_COS_KEY_RE.match(key)
    if m:
        ts = int(m.group(1))
        ms = int(m.group(2))
        if ms // 1000 == ts and abs(now - ts) <= COS_CMD_MAX_AGE:
            return (0, ts, key)
    m2 = _TS_PREFIX_COS_KEY_RE.match(key)
    if m2:
        ts = int(m2.group(1))
        if abs(now - ts) <= COS_CMD_MAX_AGE:
            return (1, ts, key)
    return (2, 0, key)


def _loads_strict(raw: str):
    """按 RFC 8259 严格解析 JSON（基于 msgspec.json.decode + 全深度有限数守卫），杜绝 NaN / ±Infinity 及 1e400 溢出数值。"""
    if not isinstance(raw, (str, bytes, bytearray)):
        raise TypeError(f"文本类型不对：{type(raw).__name__}")
    import math  # noqa: PLC0415
    import msgspec  # noqa: PLC0415
    obj = msgspec.json.decode(raw)
    # 深度遍历解析后的任意层级对象，严拒 NaN / Infinity / -Infinity 等非有限浮点数
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, float):
            if not math.isfinite(cur):
                raise ValueError(f"非法非有限数字：{cur}")
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return obj


def _envelope(pin: str, raw: str, *, cmd_only: bool = False) -> "tuple[dict | None, str]":
    """严格解析一封信封并核验格式、PIN、（`cmd_only` 时）类型与整数 `ts`：合格返回 `(信封, "")`，否则 `(None, 拒绝原因码)`。"""
    try:
        msg = _loads_strict(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None, "malformed_json"
    if not isinstance(msg, dict):
        return None, "not_object"
    if str(msg.get("pin") or "") != pin:
        return None, "bad_pin"
    if cmd_only and msg.get("kind") != "cmd":
        return None, "not_cmd"
    ts = msg.get("ts")
    if not isinstance(ts, int) or isinstance(ts, bool):
        return None, "bad_ts"
    return msg, ""


def cos_action_max_age(action: str) -> int:
    """按动作类型返回 COS 通道允许的最大指令年龄（秒）：仅实时 10 分钟、即时开跑 12 小时、配置排班 7 天。"""
    act = str(action or "").strip()
    if act in COS_LIVE_ONLY_ACTIONS:
        return COS_LIVE_MAX_AGE
    if act in COS_IMMEDIATE_ACTIONS:
        return COS_IMMEDIATE_MAX_AGE
    return COS_CMD_MAX_AGE


def pack(pin: str, body: dict, kind: str = "cmd", *, gz: bool = False, cmd_id: "str | None" = None) -> str:
    """把一条消息装进 PIN 校验信封；`gz=True` 时正文做 gzip+base64 压缩，`cmd_id` 用于双通道跨端去重。"""
    env: dict = {"v": 1, "kind": kind, "pin": pin, "ts": int(time.time())}
    if cmd_id:
        env["cmd_id"] = str(cmd_id)
    if gz:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        env["gz"] = base64.b64encode(gzip.compress(raw.encode("utf-8"))).decode("ascii")
    else:
        env["body"] = body
    return json.dumps(env, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def pack_chunks(pin: str, body: dict, kind: str, room: int) -> "list[str]":
    """当状态过大无法单条发出时，切成多条普通消息（共享 sid，带片号 i/n，便于手机端拼完整后再渲染）。"""
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    blob = base64.b64encode(gzip.compress(raw.encode("utf-8"))).decode("ascii")
    sid = hashlib.sha1(f"{time.time()}{len(blob)}".encode()).hexdigest()[:10]
    slices = [blob[i:i + room] for i in range(0, len(blob), room)] or [""]
    now = int(time.time())
    return [json.dumps({"v": 1, "kind": kind, "pin": pin, "ts": now,
                        "sid": sid, "i": i, "n": len(slices), "gzp": s},
                       ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            for i, s in enumerate(slices)]


def unpack(pin: str, raw: str, *, now: "float | None" = None, max_age: int = MAX_AGE) -> "dict | None":
    """拆开信封并核验 PIN 与有效期（ntfy 通道默认 24 小时，COS cmd/* 通道传 7 天 COS_CMD_MAX_AGE）。"""
    msg = _envelope(pin, raw)[0]
    if msg is None:
        return None
    ts = msg["ts"]
    age = (now if now is not None else time.time()) - ts
    if abs(age) > max_age:
        log.info("信箱里那条指令太老了（%s 发出，%.1f 小时前），丢弃", _bj(ts), age / 3600)
        return None
    if "gz" in msg and "body" not in msg:
        try:
            msg["body"] = _loads_strict(
                gzip.decompress(base64.b64decode(msg["gz"])).decode("utf-8"))
        except Exception:
            log.warning("信箱里那条消息解压失败，丢弃", exc_info=True)
            return None
    return msg


def stale_cmd(pin: str, raw: str, *, now: "float | None" = None, max_age: int = MAX_AGE) -> bool:
    """判断一条匹配本机 PIN 的指令是否已超过当前通道有效期（超期后标已处理或清理，防止反复重读刷屏）。"""
    msg = _envelope(pin, raw, cmd_only=True)[0]
    return msg is not None and abs((now if now is not None else time.time()) - msg["ts"]) > max_age


def cmd_dedup_id(msg: "dict | None", env: "dict | None" = None, fallback: str = "") -> str:
    """跨 ntfy 与 COS 双通道的统一去重主键：优先用客户端 `cmd_id`，旧版无 `cmd_id` 消息回退 ntfy `id`。"""
    cid = str((msg or {}).get("cmd_id") or "").strip()
    if cid:
        return cid
    eid = str((env or {}).get("id") or "").strip()
    return eid or fallback


def _bj(ts, fmt: str = "%m-%d %H:%M:%S") -> str:
    """把 Unix 秒转成服务器（北京）可读时刻，无法转换时返回 `?`。"""
    try:
        return datetime.fromtimestamp(int(ts), tz=SERVER_TZ).strftime(fmt)
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


# 手机页面每次打开/保活都会发的高频心跳指令，不记进普通指令日志以免刷屏。
_QUIET_ACTIONS = ("refresh", "watch")


def stamp(msg: dict, env: dict, via: str) -> dict:
    """给指令正文贴上来源元信息 `_meta`（发出时间、ntfy/COS 来源、cmd_id、ntfy_id）并记一行人话日志。"""
    raw_body = msg.get("body")
    body = dict(raw_body) if isinstance(raw_body, dict) else {}
    ts = msg.get("ts")
    ntime = env.get("time")
    mid = str(env.get("id") or "")
    cid = str(msg.get("cmd_id") or "").strip()
    meta: dict = {"sent": ts, "ntfy_time": ntime, "ntfy_id": mid, "via": via}
    if cid:
        meta["cmd_id"] = cid
    if env.get("cos_key"):
        meta["cos_key"] = str(env["cos_key"])
    body["_meta"] = meta
    action = str(body.get("action") or "")
    if action not in _QUIET_ACTIONS:
        if via == "cos":
            log.info("📱 收到手机指令 %s：%s 发出（北京），云端 COS 补收，id %s",
                     action or "?", _bj(ts), cid or env.get("cos_key") or "?")
        else:
            log.info("📱 收到手机指令 %s：%s 发出（北京），ntfy %s 收到，id %s，%s",
                     action or "?", _bj(ts), _bj(ntime), cid or mid or "?",
                     "开机读信箱积压" if via == "backlog" else "在线收到")
    return body


STATE_PREFIX = "state"


def state_key(topic: str) -> str:
    """本机状态在 COS 上的固定对象键（App 端用相同公式算出来直读）。"""
    t = (topic or "").strip().lower()
    return f"{STATE_PREFIX}/{hashlib.sha256(t.encode('utf-8')).hexdigest()[:32]}.json"


def hb_key(topic: str) -> str:
    """本机心跳在 COS 上的固定对象键，与 state_key 紧挨着避免拼错。"""
    return state_key(topic)[:-len(".json")] + ".hb.json"


def cos_put(cos, key: str, data: bytes, timeout: float, *, public: bool = True,
            content_type: str = "application/json; charset=utf-8", retry: bool = True) -> "str | None":
    """往 COS 写一个对象（默认公有读无缓存，供 App 直接读取；成功返回 None，失败返回原因不抛异常）。"""
    try:
        headers = {"Authorization": cos.authorization("PUT", key),
                   "Cache-Control": "no-store",
                   "Content-Type": content_type,
                   "User-Agent": _UA}
        if public:
            headers["x-cos-acl"] = "public-read"
        url = f"https://{cos.host}/" + _url_quote(key, safe="/")
        req = urllib.request.Request(url, data=data, method="PUT", headers=headers)

        def once(left):
            with urllib.request.urlopen(req, timeout=left) as r:
                return r.status

        status = netretry.call(once, "写腾讯云", timeout, detail=key) if retry else once(timeout)
    except urllib.error.HTTPError as exc:
        return f"回 {exc.code}"
    except Exception as exc:  # noqa: BLE001 - 通道写失败只回报原因，绝不抛异常中断上层
        return str(exc) or type(exc).__name__
    return None if 200 <= status < 300 else f"回 {status}"


def _cos_retry_limit(timeout: float) -> float:
    """给单次超时的 COS 读/列/删留足 netretry 重试预算：单次仍限 timeout，总额可覆盖 2 次超时＋退避。"""
    t = float(timeout)
    return max(t * 2.5, t + 4.0)


def cos_get(cos, key: str, timeout: float) -> "tuple[bytes | None, str]":
    """从 COS 签名读取单个对象：存在返回 (bytes, '')，404 返回 (None, '')，其余失败返回 (None, 原因)。"""
    try:
        url = f"https://{cos.host}/" + _url_quote(key, safe="/")
        req = urllib.request.Request(url,
                                     headers={"Authorization": cos.authorization("GET", key),
                                              "User-Agent": _UA})

        def once(left):
            with urllib.request.urlopen(req, timeout=min(left, timeout)) as r:
                return r.read()

        return netretry.call(once, "读腾讯云", _cos_retry_limit(timeout), detail=key), ""
    except urllib.error.HTTPError as exc:
        return None, ("" if exc.code == 404 else f"回 {exc.code}")
    except Exception as exc:  # noqa: BLE001 - 读失败只回报原因，不抛异常
        return None, str(exc) or type(exc).__name__


def cos_list(cos, prefix: str, timeout: float) -> "tuple[list[str] | None, str]":
    """列举 COS 指定前缀下的全部对象键（走 netretry 限时重试；失败返回 (None, 原因)，不抛异常）。"""
    def once(left):
        return cos.list_objects(prefix, timeout=min(left, timeout))
    try:
        return netretry.call(once, "列腾讯云目录", _cos_retry_limit(timeout), detail=prefix), ""
    except urllib.error.HTTPError as exc:
        return None, f"回 {exc.code}"
    except Exception as exc:  # noqa: BLE001 - 列表失败只回报原因，不中断监听循环
        return None, str(exc) or type(exc).__name__


def cos_delete(cos, key: str, timeout: float) -> "str | None":
    """删除 COS 桶内指定对象（404 视为已删净；成功返回 None，失败返回原因不抛异常）。"""
    def once(left):
        cos.delete_object(key, timeout=min(left, timeout))
    try:
        netretry.call(once, "删腾讯云对象", _cos_retry_limit(timeout), detail=key)
        return None
    except urllib.error.HTTPError as exc:
        return None if exc.code == 404 else f"回 {exc.code}"
    except Exception as exc:  # noqa: BLE001 - 删除失败只记日志，去重表已防重跑
        return str(exc) or type(exc).__name__


def state_cos(cfg):
    """按本机 COS_* 配置构造状态/心跳桶客户端；未配齐时返回 None（退回 ntfy 分片发送）。"""
    keys = [getattr(cfg, f"cos_{k}", "") or "" for k in ("secret_id", "secret_key", "bucket", "region")]
    if not all(keys):
        return None
    from ark_relay.features.evidence import Cos  # noqa: PLC0415
    return Cos(*keys)


def diag_cos(cfg):
    """按本机 COS 密钥 + `cos_diag_bucket`（默认 ark-diag-1315873325）构造离线指令补收桶客户端。"""
    sid = getattr(cfg, "cos_secret_id", "") or ""
    skey = getattr(cfg, "cos_secret_key", "") or ""
    bucket = getattr(cfg, "cos_diag_bucket", "") or ""
    region = getattr(cfg, "cos_region", "") or "ap-shanghai"
    if not (sid and skey and bucket):
        return None
    from ark_relay.features.evidence import Cos  # noqa: PLC0415
    return Cos(sid, skey, bucket, region)


def _inspect_cos_cmd(pin: str, raw: str, *, now: float) -> "tuple[dict | None, str]":
    """核验单个 COS `cmd/*.json` 对象的格式、PIN、类型与按动作区分的有效期。

    返回 `(合法信封字典, "")` 或 `(None, 拒绝原因码)`；凡返回 None 的对象均永远不可能变合法，应立即清理出 COS。
    """
    msg, why = _envelope(pin, raw, cmd_only=True)
    if msg is None:
        return None, why
    ts = msg["ts"]
    age = now - ts
    if abs(age) > COS_CMD_MAX_AGE:
        log.info("COS 离线指令太老了（%s 发出，%.1f 小时前），丢弃并清理", _bj(ts), age / 3600)
        return None, "expired"
    if "gz" in msg and "body" not in msg:
        try:
            msg["body"] = _loads_strict(
                gzip.decompress(base64.b64decode(msg["gz"])).decode("utf-8"))
        except Exception:
            log.warning("云端离线指令解压失败，已丢弃并清理", exc_info=True)
            return None, "bad_gz"
    body = msg.get("body")
    if not isinstance(body, dict):
        return None, "bad_body"
    action = str(body.get("action") or "").strip()
    limit = cos_action_max_age(action)
    if abs(age) > limit:
        log.info("COS 离线指令 %s 已超出 %.1f 小时有效期（%s 发出，%.1f 小时前），丢弃并清理",
                 action or "?", limit / 3600, _bj(ts), age / 3600)
        return None, "expired"
    return msg, ""


def fetch_cos_cmds(
    cos,
    pin: str,
    seen: "set[str]",
    *,
    timeout: float = COS_TIMEOUT,
    now: "float | None" = None,
    max_sec: float = COS_FETCH_BUDGET_SEC,
) -> "tuple[list[dict], list[str], str]":
    """从 COS 离线指令桶补收 `cmd/*.json`（配置 7 天、即时开跑 12 小时、跨通道按 cmd_id 去重）。

    - 路径穿越键（如 `cmd/../`）：直接忽略，绝不读也不删；
    - 优先读取合法近期指令键，再清理匿名垃圾/超期键，避免低字典序垃圾把真指令挤出时间预算；
    - 已在 `seen` 里的重复指令：不返回执行，且立即 `DELETE` 清理云端残留；
    - 畸形 JSON / 坏信封 / 错 PIN / 非 cmd / 已超期（7 天或 12 小时）：立即 `DELETE` 清理；
      单轮错 PIN 仅在结尾汇总记 1 条纯中文 WARNING，防止匿名写入刷爆企微群；
    - 有效新指令：按发出时刻升序返回，这里不删：由调用方执行完（或确认不执行）后调 `ack_cos_cmd` 删除；
    - 单次调用受 `max_sec` 墙钟预算限制，防止异常堆积时无限阻塞开机或关机。
    """
    keys, err = cos_list(cos, COS_CMD_PREFIX, timeout)
    if keys is None:
        return [], [], err
    check_now = time.time() if now is None else now
    obj_keys = sorted(
        (k for k in keys if _is_safe_cos_cmd_key(k)),
        key=lambda k: _cos_cmd_key_priority(k, check_now),
    )
    out: list[dict] = []
    fresh: list[str] = []
    bad_pin_count = 0
    bad_fmt_count = 0
    read_err_count = 0
    deadline = (_monotonic() + max_sec) if (max_sec and max_sec > 0) else None
    for idx, key in enumerate(obj_keys):
        if deadline is not None and _monotonic() >= deadline:
            log.info("本次 COS 离线指令补收达到 %.0f 秒预算上限（已处理 %d/%d 个），剩余留待下一轮巡检继续",
                     max_sec, idx, len(obj_keys))
            break
        raw, gerr = cos_get(cos, key, timeout)
        if raw is None:
            if gerr:
                read_err_count += 1
                log.info("读取腾讯云离线指令 %s 没成（%s），留待下次补收", key, gerr)
            continue
        raw_msg = raw.decode("utf-8", "replace")
        msg, bad_reason = _inspect_cos_cmd(pin, raw_msg, now=check_now)
        if msg is None:
            if bad_reason == "bad_pin":
                bad_pin_count += 1
                log.debug("云端离线指令对象 %s 口令不匹配，拒绝执行并立即清理", key)
            elif bad_reason != "expired":
                bad_fmt_count += 1
                log.info("COS 离线指令对象 %s 格式非法（%s），立即清理", key, bad_reason)
            if derr := cos_delete(cos, key, timeout):
                log.info("清理无效 COS 离线指令 %s 没成（%s）", key, derr)
            continue
        dedup_id = cmd_dedup_id(msg, fallback=key)
        if dedup_id in seen:
            # 另一条通道（如 ntfy 在线/开机积压）已经执行过同 cmd_id：直接删掉 COS 副本，绝不重复执行
            if derr := cos_delete(cos, key, timeout):
                log.info("清理已执行 COS 离线指令 %s 没成（%s）", key, derr)
            continue
        seen.add(dedup_id)
        fresh.append(dedup_id)
        env = {"id": "", "time": msg.get("ts"), "cos_key": key}
        out.append(stamp(msg, env, "cos"))
    if bad_pin_count:
        # 匿名只写桶允许外部写入，每轮最多汇总 1 条纯中文告警，杜绝错口令对象逐条刷群
        log.warning("云端补收发现 %d 条口令不对的离线指令，已忽略并清理", bad_pin_count)
    if bad_fmt_count:
        log.warning("云端补收发现 %d 条格式不对的离线指令，已忽略并清理", bad_fmt_count)
    if read_err_count:
        log.info("云端补收有 %d 条离线指令暂时没读出来，留待下次再试", read_err_count)
    # 按毫秒级发出时刻升序（补收来的 sent 已核验为 7 天内的正整数秒，与顺序账同一取时口径）
    out.sort(key=lambda b: OrderLedger.raw_ts_ms(b) or 0)
    return out, fresh, ""


HEARTBEAT_SEC = 30       # 有人看页面时的默认心跳间隔（秒）
WATCH_LEASE_SEC = 600    # 一次「我在看」租约持续 10 分钟
HB_SLOW_SEC = 300        # 当天 ntfy 用量超过 HB_FAST_UNTIL 后降频到 5 分钟
HB_CRAWL_SEC = 1800      # 超过 HB_SLOW_UNTIL 后降频到 30 分钟
HB_FAST_UNTIL = 100
HB_SLOW_UNTIL = 180
HB_KICK_GAP = 60         # 60 秒内刚发过心跳就不再因重复 watch 立刻再发
NTFY_DAILY_LIMIT = 250   # ntfy 匿名同 IP 每日 250 条限额（UTC 0 点 / 北京 8 点清零）
HB_STOP_AT = 200         # 达到 200 条停发 ntfy 心跳，只写 COS
NOTICE_STOP_AT = 230     # 达到 230 条连状态短通知也不发 ntfy，只写 COS
NTFY_ACCOUNT = f"{NTFY}/v1/account"
QUOTA_SYNC_SEC = 1800


class Quota:
    """记录本机今天（按 ntfy 的 UTC 日期）往 ntfy 发了多少条消息，避免把 250 条额度用光。

    同时支持向 ntfy `/v1/account` 校准同 IP 下所有设备的真实消耗，并在收到 42908 时落盘标记今日额度已满。
    """

    _lock = threading.RLock()
    # 内存兜底记录各状态目录被 ntfy 拒收的 UTC 日期，防止写盘失败时同一天反复刷群告警。
    _full_day: dict = {}
    # 每个状态目录每天最多清一次 7 天前的旧计数账本，避免无限制堆积。
    _pruned_day: dict = {}
    KEEP_DAYS = 7

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)

    @staticmethod
    def day(now: "float | None" = None) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))

    def _file(self) -> Path:
        return self.state_dir / f"ntfy-{self.day()}.json"

    def _prune_old_files(self) -> None:
        today = self.day()
        key = str(self.state_dir)
        if self._pruned_day.get(key) == today:
            return
        self._pruned_day[key] = today
        cutoff = self.day(time.time() - self.KEEP_DAYS * 86400)
        try:
            entries = list(self.state_dir.glob("ntfy-????-??-??.json"))
        except OSError:
            log.info("清理旧手机信箱计数账本时列目录失败", exc_info=True)
            return
        for p in entries:
            stem_day = p.stem[len("ntfy-"):]
            if stem_day < cutoff:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    log.debug("清理过期手机信箱计数账本失败：%s", p.name)
                    log.info("清理过期手机信箱计数账本失败", exc_info=True)

    def read(self, *, strict: bool = False) -> dict:
        """读取今日账本；新的一天文件尚不存在返回空字典，读盘异常或内容损坏必记告警；strict=True 时抛错拒覆写。"""
        path = self._file()
        try:
            with self._lock:
                text = path.read_text(encoding="utf-8")
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("ntfy quota root is not a JSON object")
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.debug("读取手机信箱每日计数账本 %s 失败：%s", path, exc)
            if strict:
                log.warning("手机信箱每日计数账本读不出来，本次拒绝覆写以免清空今日用量", exc_info=True)
                raise
            log.warning("手机信箱每日计数账本读不出来，按空重新计数", exc_info=True)
            return {}

    def _write(self, data: dict) -> None:
        """原子写回今日账本并清理 7 天前旧账本；磁盘不可写时明确记告警，不再静默吞掉 OSError。"""
        path = self._file()
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
            atomic_write_text(path, json.dumps(data, ensure_ascii=False))
        except OSError as exc:
            log.debug("写入手机信箱每日计数账本 %s 失败：%s", path, exc)
            log.warning("手机信箱每日计数账本写不进去，本次用量未记账", exc_info=True)
            return
        self._prune_old_files()

    def add(self, kind: str, n: int = 1) -> None:
        with self._lock:
            try:
                data = self.read(strict=True)
            except (OSError, ValueError):
                return
            try:
                data[kind] = int(data.get(kind) or 0) + n
            except (TypeError, ValueError):
                data[kind] = n
            self._write(data)

    def count(self, kind: str) -> int:
        try:
            return int(self.read().get(kind) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _own(data: dict) -> int:
        """统计中继自己发出的条数（跳过布尔值 full 和同步字典 ntfy）。"""
        return sum(v for k, v in data.items()
                   if k != "full" and isinstance(v, int) and not isinstance(v, bool))

    def own(self) -> int:
        """中继本机账本记录的今日自发条数。"""
        return self._own(self.read())

    def total(self) -> int:
        """今日同 IP 在 ntfy 上的总用量（取校准基数+后续增量与本地自发条数的较大值）。"""
        data = self.read()
        own = self._own(data)
        seen = data.get("ntfy")
        if isinstance(seen, dict):
            try:
                return max(own, int(seen["n"]) + own - int(seen["own"]))
            except (KeyError, TypeError, ValueError):
                log.info("手机信箱每日计数账本里的校准数据格式损坏，改按本机计数算")
        return own

    def sync(self, account) -> "int | None":
        """用 ntfy `/v1/account` 的真实计数校准账本；剩余 0 条时自动记满。"""
        stats = account.get("stats") if isinstance(account, dict) else None
        try:
            n = int(stats["messages"])
            left = int(stats["messages_remaining"])
        except (TypeError, KeyError, ValueError):
            return None
        with self._lock:
            try:
                data = self.read(strict=True)
            except (OSError, ValueError):
                return n
            data["ntfy"] = {"n": n, "own": self._own(data), "at": int(time.time())}
            self._write(data)
        if left <= 0:
            self.mark_full(f"ntfy 自己的计数：今天已用 {n} 条，剩 0 条")
        return n

    def mark_full(self, why: str = "") -> bool:
        """标记今日 ntfy 额度已用尽（同一 UTC 日仅首次返回 True 并输出一条群告警）。"""
        with self._lock:
            if self._full_day.get(str(self.state_dir)) == self.day():
                return False
            try:
                data = self.read(strict=True)
            except (OSError, ValueError):
                # 盘上账本损坏/不可读时仍记内存满额标记保护当日通道，但不拿空壳覆写盘上文件。
                self._full_day[str(self.state_dir)] = self.day()
                own = 0
            else:
                if data.get("full") is True:
                    self._full_day[str(self.state_dir)] = self.day()
                    return False
                data["full"] = True
                self._full_day[str(self.state_dir)] = self.day()
                self._write(data)
                own = self._own(data)
        log.warning("手机信箱今天 %d 条的额度用完了（中继这一天自己发了 %d 条）："
                    "北京时间 8 点信箱清零之前，中继不再往信箱发心跳和状态通知，"
                    "手机经信箱发来的指令信箱有时也拒收；腾讯云存储上的状态和心跳照常写，手机打开或刷新时读得到\n原因：%s",
                    NTFY_DAILY_LIMIT, own, why or "ntfy 回 42908")
        return True

    def full(self) -> bool:
        return (self.read().get("full") is True
                or self._full_day.get(str(self.state_dir)) == self.day())

    def stops_beats(self) -> bool:
        """是否已到达停止发 ntfy 心跳的阈值（COS 心跳不受影响）。"""
        return self.full() or self.total() >= HB_STOP_AT


def ntfy_account(timeout: float = 10) -> dict:
    """查询 ntfy `/v1/account` 获取当前 IP 的限额与今日已用条数。"""
    req = urllib.request.Request(NTFY_ACCOUNT, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")


def _ntfy_code(exc) -> "tuple[int, str]":
    """从 ntfy 返回的 HTTPError 正文里提取错误码（区分 42901 突发限流与 42908 当日配额耗尽，并缓存避免二次读空）。"""
    cached = getattr(exc, "_ark_ntfy_code", None)
    if isinstance(cached, tuple) and len(cached) == 2:
        return cached
    try:
        raw = exc.read()
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        data = json.loads(text or "{}")
        res = (int(data.get("code") or 0), str(data.get("error") or "")) if isinstance(data, dict) else (0, "")
    except Exception:  # noqa: BLE001
        log.debug("解析手机信箱错误响应体失败", exc_info=True)
        res = (0, "")
    try:
        setattr(exc, "_ark_ntfy_code", res)
    except Exception:  # noqa: BLE001
        pass
    return res


SEEN_WAIT_WHY = "state.json 暂时读不出来，拿不到已处理指令名单"


class SeenUnread(OSError):
    """开机读不到 state.json 里的已处理指令名单，拒绝在无去重表的情况下盲读信箱。"""


def _why(exc: BaseException) -> str:
    """把网络/HTTP 异常压成一行人话原因，供日志和告警使用。"""
    if isinstance(exc, SeenUnread):
        return str(exc) or SEEN_WAIT_WHY
    if isinstance(exc, urllib.error.HTTPError):
        code, text = _ntfy_code(exc)
        return f"ntfy 回 {exc.code}" + (f" {code}" if code else "") + (f" {text}" if text else "")
    if isinstance(exc, urllib.error.URLError):
        return f"连不上：{exc.reason}"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _idle_timeout(exc: BaseException) -> bool:
    """判断异常是否为已建立长连接的正常读超时（而非建连失败）。"""
    return isinstance(exc, TimeoutError) or (
        isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError))


def _retry_after(exc) -> float:
    """Retry-After 可以是秒数或 HTTP 日期，不能因本地上限提前重发。"""
    hint = (getattr(exc, "headers", None) or {}).get("Retry-After")
    if not hint:
        return 0.0
    try:
        return max(0.0, float(hint))
    except (TypeError, ValueError):
        try:
            return max(0.0, parsedate_to_datetime(hint).timestamp() - time.time())
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            return 0.0


# ---------- 手机配置指令新旧顺序账本（OrderLedger）：防跨通道旧指令覆盖新设置，抵御远未来时钟偏斜 ----------

# 手机相对本机允许的最大时钟偏快幅度（5 分钟 = 300,000 毫秒）；
# 超过此上限即视为远未来异常时钟，既不写入顺序账，也在读盘和合并写盘时自动过滤。
MAX_CLOCK_SKEW_MS = 300_000
# 顺序账默认最多保留最近活跃的多少个配置主键。
DEFAULT_ORDER_KEEP = 256
# 远未来时钟告警的近期指令标识去重上限，防止同一条指令经排序、预检、认领重复刷告警。
_SKEW_WARN_KEEP = 256

_skew_warn_lock = threading.Lock()
_skew_warned_ids: list[str] = []


def _now_ms_default() -> int:
    """返回当前本机时钟的整数毫秒时间戳。"""
    return int(time.time() * 1000)


def _warn_skew_once(token: str) -> None:
    """对同一条远未来偏快指令最多发出 1 条纯中文群告警，避免在排序与认领步骤重复刷群。"""
    with _skew_warn_lock:
        if token and token in _skew_warned_ids:
            return
        if token:
            _skew_warned_ids.append(token)
            if len(_skew_warned_ids) > _SKEW_WARN_KEEP:
                del _skew_warned_ids[:-_SKEW_WARN_KEEP]
    log.warning("手机发来的指令时间比本机快了超过 5 分钟，已交由这边核对时钟；本次照常执行，但不按该偏快时间锁住后续正常指令")


class OrderLedger:
    """配置/开关类指令的单调时间戳账本（带 5 分钟远未来偏斜保护与异常值容错）。"""

    MAX_CLOCK_SKEW_MS = MAX_CLOCK_SKEW_MS

    def __init__(self, keep: int = DEFAULT_ORDER_KEEP, *, now_ms=None):
        self.keep = max(1, int(keep))
        self._now_ms = now_ms if now_ms is not None else _now_ms_default
        self.entries: dict[tuple[str, str], int] = {}
        self._skew_warned = False

    def current_ms(self) -> int:
        """获取当前本机毫秒时刻（测试可注入假时钟）。"""
        return int(self._now_ms())

    @staticmethod
    def decode_key(raw: object) -> "tuple[str, str] | None":
        """把状态文件里的顺序账键名还原回 `(类别, 目标键)`；格式损坏时返回 None。"""
        if not isinstance(raw, str) or "|" not in raw:
            return None
        cat, target = raw.split("|", 1)
        return (cat, target) if cat else None

    @classmethod
    def is_valid_ts(cls, ts_ms: object, now_ms: int) -> bool:
        """判断毫秒时间戳是否为正整数且未超出本机时间 + 5 分钟上限（拒绝布尔、浮点、负数、0 与远未来值）。"""
        return (
            isinstance(ts_ms, int)
            and not isinstance(ts_ms, bool)
            and 0 < ts_ms <= int(now_ms) + cls.MAX_CLOCK_SKEW_MS
        )

    @staticmethod
    def raw_ts_ms(body: "dict | None") -> "int | None":
        """从指令 `_meta` 提取原始毫秒发出时刻（优先取与 `sent` 对齐的 13 位 `cmd_id` 毫秒前缀，否则 `sent * 1000`）。"""
        meta = (body or {}).get("_meta") or {}
        sent = meta.get("sent")
        if not isinstance(sent, int) or isinstance(sent, bool):
            nt = meta.get("ntfy_time")
            sent = nt if isinstance(nt, int) and not isinstance(nt, bool) else None
        if sent is None or sent <= 0:
            return None
        cid = str(meta.get("cmd_id") or "").strip()
        head = cid.split("-", 1)[0] if "-" in cid else ""
        if len(head) == 13 and head.isdigit():
            ms = int(head)
            if ms // 1000 == sent:
                return ms
        return sent * 1000

    def load_dict(self, raw_order: object, *, now_ms: "int | None" = None) -> "dict[tuple[str, str], int]":
        """从状态文件的 `queues.phone_order` 加载有效项，丢弃损坏或远未来异常项并汇总记告警。"""
        cur_ms = self.current_ms() if now_ms is None else int(now_ms)
        if raw_order is None:
            return dict(self.entries)
        if not isinstance(raw_order, dict):
            log.debug("手机指令新旧顺序账本格式不是字典（%s）", type(raw_order).__name__)
            log.info("手机指令新旧顺序账本格式不对，已忽略")
            return dict(self.entries)
        dropped = 0
        for rk, rv in raw_order.items():
            dk = self.decode_key(rk)
            if dk is None or not self.is_valid_ts(rv, cur_ms):
                dropped += 1
                continue
            prev = self.entries.get(dk)
            if prev is None or rv > prev:
                self.entries[dk] = rv
        if dropped:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("读取手机指令新旧顺序账本时丢弃了 %d 条损坏或异常时间记录", dropped, extra=errwatch.no_hold())
        return dict(self.entries)

    def merge_snapshot(
        self,
        cur: object,
        current: "dict[tuple[str, str], int] | None" = None,
        *,
        keep: "int | None" = None,
        now_ms: "int | None" = None,
    ) -> "dict[str, int]":
        """合并磁盘旧账与内存新账：两边先过滤非整数/布尔/`<= 0`/超 5 分钟远未来项（丢弃时汇总告警），再同键取大并保留最近 `keep` 条。"""
        cur_ms = self.current_ms() if now_ms is None else int(now_ms)
        limit = self.keep if keep is None else max(1, int(keep))
        merged: dict[str, int] = {}
        dropped = 0
        if cur is not None and not isinstance(cur, dict):
            log.debug("合并手机指令新旧顺序账本时磁盘旧账格式不是字典（%s）", type(cur).__name__)
            log.info("合并手机指令新旧顺序账本时磁盘旧账格式不对，已忽略")
        elif isinstance(cur, dict):
            for rk, rv in cur.items():
                if self.decode_key(rk) is not None and self.is_valid_ts(rv, cur_ms):
                    merged[rk] = rv
                else:
                    dropped += 1
        source = self.entries if current is None else current
        for dk, dv in source.items():
            if not self.is_valid_ts(dv, cur_ms):
                dropped += 1
                continue
            ek = f"{dk[0]}|{dk[1]}"  # 编码成状态文件单串键名，与 decode_key 互逆
            prev = merged.get(ek)
            if prev is None or dv > prev:
                merged[ek] = dv
        if dropped:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("合并手机指令新旧顺序账本时丢弃了 %d 条损坏或异常时间记录", dropped, extra=errwatch.no_hold())
        if len(merged) > limit:
            top = sorted(merged.items(), key=lambda kv: kv[1], reverse=True)[:limit]
            merged = dict(top)
        return merged

    def sanitize_ts(self, ts_ms: "int | None", *, now_ms: "int | None" = None, warn: bool = True) -> "int | None":
        """核验单条来件毫秒时刻：正常时间原样返回；若比本机快超 5 分钟，告警一次并返回 None，避免毒化顺序账。"""
        if ts_ms is None or isinstance(ts_ms, bool) or not isinstance(ts_ms, int) or ts_ms <= 0:
            return None
        cur_ms = self.current_ms() if now_ms is None else int(now_ms)
        if ts_ms > cur_ms + self.MAX_CLOCK_SKEW_MS:
            if warn and not self._skew_warned:
                self._skew_warned = True
                log.warning("手机发来的指令时间比本机快了超过 5 分钟，已交由这边核对时钟；本次照常执行，但不按该偏快时间锁住后续正常指令")
            return None
        return ts_ms


def sanitize_cmd_ts(body: "dict | None", *, now_ms: "int | None" = None) -> "int | None":
    """信箱排序与单调守卫的统一取时入口：远未来超 5 分钟时钟只告警 1 次且返回 None，绝不锁死后续正常指令。"""
    ts_ms = OrderLedger.raw_ts_ms(body)
    if ts_ms is None:
        return None
    cur_ms = _now_ms_default() if now_ms is None else int(now_ms)
    if ts_ms > cur_ms + MAX_CLOCK_SKEW_MS:
        meta = (body or {}).get("_meta") or {}
        token = str(meta.get("cmd_id") or meta.get("ntfy_id") or meta.get("cos_key") or ts_ms).strip()
        _warn_skew_once(token)
        return None
    return ts_ms


# ---------- 按需心跳（有人打开手机页才发，按 ntfy 用量降频，同步写 COS） ----------

HB_COS_SEC = HEARTBEAT_SEC


class Heartbeat:
    """按需心跳器：有人盯着手机页才发心跳，同时把每跳同步写到 COS 供 App 直读；关机/停服务时发 bye。"""

    def __init__(self, topic: str, state_dir: Path, post=None, cos=None, account=None, live_fn=None):
        self.topic = (topic or "").strip()
        self.url = f"{NTFY}/{self.topic}-hb"
        self.state_dir = Path(state_dir)
        self.quota = Quota(self.state_dir)
        self.cos = cos
        self._live_fn = live_fn
        self._lock = threading.Lock()
        self._lease = 0.0
        self._last = 0.0          # 上次发 ntfy 心跳的时刻
        self._ntfy_ok = True      # 用于同一轮 ntfy 故障只报一次告警
        self._cos_last = 0.0      # 上次写 COS 心跳的时刻
        self._cos_ok = True       # 用于同一轮 COS 故障只报一次告警
        self._cos_down = None     # 本轮 COS 连续写失败的起点时刻
        self._cos_why = ""        # 首次失败原因
        self._cos_told = False    # 是否已报群告警
        # 上机自检 #56 读取的本进程 COS 心跳统计
        self.cos_ok_n = 0
        self.cos_fail_n = 0
        self.cos_last_ok = 0.0
        self._synced = 0.0        # 上次向 ntfy 校准真实用量的时刻
        self._stop_told = ""      # 今日已记录停发 ntfy 心跳的 UTC 日期
        self._kick = threading.Event()
        self._post = post or self._http_post
        self._account = account if account is not None else (None if post else ntfy_account)

    def _http_post(self, payload: bytes, title: str) -> None:
        req = urllib.request.Request(self.url, data=payload, method="POST",
                                     headers={"User-Agent": _UA, "Title": title})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
        except urllib.error.HTTPError as exc:
            code, text = _ntfy_code(exc)
            if code == 42908:
                self.quota.mark_full(f"心跳被 ntfy 拒：{text or '42908'}")
            raise

    def sync_quota(self) -> None:
        """向 ntfy 查询同 IP 今日真实用量并校准账本；查不到不报错，沿用本地账本。"""
        if self._account is None:
            return
        with self._lock:
            self._synced = time.time()
        try:
            n = self.quota.sync(self._account())
        except Exception:  # 查询可选，失败静默沿用本地账本
            log.debug("ntfy 的计数没读到，按中继自己的账本算", exc_info=True)
            return
        if n is not None:
            log.info("📱 ntfy 今天这个 IP 已用 %d 条（中继自己发的 %d 条）", n, self.quota.own())

    def watch(self) -> None:
        """收到手机端 watch：续约 10 分钟并唤醒心跳线程立即回一跳。"""
        with self._lock:
            self._lease = time.time() + WATCH_LEASE_SEC
        self._kick.set()

    def close(self) -> None:
        """唤醒心跳等待事件以便尽快退出。"""
        self._kick.set()

    def watched(self) -> bool:
        with self._lock:
            return time.time() < self._lease

    def sent_today(self) -> int:
        """今天（UTC 日）发出的 ntfy 心跳数。"""
        return self.quota.count("hb")

    def interval(self) -> int:
        total = self.quota.total()
        if total < HB_FAST_UNTIL:
            return HEARTBEAT_SEC
        if total < HB_SLOW_UNTIL:
            return HB_SLOW_SEC
        return HB_CRAWL_SEC

    def pace(self) -> int:
        """写入 COS 心跳对象的预期节奏秒数。"""
        every = self.interval()
        return max(every, HB_SLOW_SEC) if self.quota.stops_beats() else every

    # 不再压低 COS 心跳真实故障 10 分钟（D210 首次即报群，同一轮故障去重不刷屏）。
    COS_OUTAGE_SEC = 0

    def cos_beat(self, bye: bool = False) -> bool:
        """把当前心跳（或下线 bye 信号）写入 COS 的 hb 对象；永不抛异常。"""
        if self.cos is None or not self.topic:
            return False
        now = time.time()
        with self._lock:
            self._cos_last = now
        body = {"at": int(now), "every": self.pace(), "cos_every": HB_COS_SEC}
        if not bye and self._live_fn is not None:
            try:
                live = self._live_fn()
                if isinstance(live, dict) and live.get("script"):
                    body["run"] = live
            except Exception:  # noqa: BLE001 - 进度读取绝不能打断心跳
                log.debug("心跳附带当前运行进度失败", exc_info=True)
        if bye:
            body["bye"] = True
            try:
                from ark_relay.features import shutdown  # noqa: PLC0415
                body["off"] = shutdown.poweroff_note(self.state_dir)
            except Exception:
                log.info("下线心跳的关机原因没整理出来", exc_info=True)
        try:
            why = cos_put(self.cos, hb_key(self.topic), json.dumps(body).encode("utf-8"),
                          COS_TIMEOUT, retry=bye)
        except Exception as exc:  # noqa: BLE001 - 签名或序列化异常绝不打断 ntfy 心跳
            why = str(exc) or type(exc).__name__
        if why:
            with self._lock:
                self.cos_fail_n += 1
                if self._cos_down is None:
                    self._cos_down, self._cos_why = now, why
                down_since = self._cos_down
                was_ok = self._cos_ok
                should_warn = bye or (not self._cos_told and (was_ok or now - down_since >= self.COS_OUTAGE_SEC))
                if should_warn and not bye:
                    self._cos_told = True
                self._cos_ok = False
            if bye:
                log.info("关机前下线心跳没写到腾讯云存储，手机端要等下次打开才知道已下线\n原因：%s", why)
            elif should_warn:
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.warning("心跳没写进腾讯云存储（从 %s 起）：这段时间手机端打开时读到的是上一跳；手机信箱心跳照旧\n原因：%s",
                            _bj(down_since, "%H:%M:%S"), why, extra=errwatch.no_hold())
            return False
        with self._lock:
            prev_down = self._cos_down
            prev_told = self._cos_told
            prev_why = self._cos_why
            self._cos_ok, self._cos_down, self._cos_why, self._cos_told = True, None, "", False
            self.cos_ok_n += 1
            self.cos_last_ok = now
        if prev_down is not None:
            log.info("心跳又写得进腾讯云了（断了 %.0f 秒%s）\n没写上的原因：%s",
                     now - prev_down, "，期间报过群" if prev_told else "", prev_why)
        return True

    def cos_report(self) -> dict:
        """给上机自检 #56 汇报本进程 COS 心跳的成败统计与当前故障状态。"""
        with self._lock:
            return {"ok": self.cos_ok_n, "failed": self.cos_fail_n, "last_ok": self.cos_last_ok,
                    "down_since": self._cos_down, "why": self._cos_why, "told": self._cos_told,
                    "cos": self.cos is not None}

    def beat(self) -> bool:
        """发一跳心跳：COS 始终写，ntfy 未到额度上限时发；返回 ntfy 是否发出。"""
        self.cos_beat()
        if self.quota.full():
            return False
        if self.quota.stops_beats():
            today = Quota.day()
            with self._lock:
                already = self._stop_told == today
                if not already:
                    self._stop_told = today
            if not already:
                log.info("📱 ntfy 今天已用 %d 条（到 %d 条就停），心跳只写腾讯云 COS，"
                         "留额度给状态通知和手机的指令", self.quota.total(), HB_STOP_AT)
            return False
        try:
            self._post(f"hb {self.interval()}".encode(), "hb")
        except Exception as exc:
            with self._lock:
                first_fail = self._ntfy_ok
                self._ntfy_ok = False
            if not self.quota.full() and first_fail:
                if isinstance(exc, (OSError, http.client.HTTPException)):
                    log.info("发心跳到手机信箱没成功，稍后再试（原因：%s）", exc or type(exc).__name__)
                    log.debug("发心跳到手机信箱没成功", exc_info=True)
                else:
                    log.info("发心跳到手机信箱没成功，稍后再试", exc_info=True)
            else:
                log.debug("心跳没发出去", exc_info=True)
            return False
        with self._lock:
            self._last = time.time()
            self._ntfy_ok = True
        self.quota.add("hb")
        return True

    def bye(self) -> None:
        """服务停止或关机前发下线信号，让手机页立刻知道机器已关机。"""
        if not self.quota.full():
            try:
                self._post(b"bye", "bye")
                self.quota.add("bye")
                log.info("📱 已发下线心跳（bye）")
            except Exception as exc:
                if not self.quota.full():
                    if isinstance(exc, (OSError, http.client.HTTPException)):
                        log.info("关机前下线心跳没发到手机信箱（原因：%s）", exc or type(exc).__name__)
                        log.debug("关机前下线心跳没发到手机信箱", exc_info=True)
                    else:
                        log.info("关机前下线心跳没发到手机信箱", exc_info=True)
                else:
                    log.debug("下线心跳没发出去", exc_info=True)
        self.cos_beat(bye=True)

    _slice_s = 1        # 测试可调短等待倍乘，避免真睡

    def loop(self, stop) -> None:
        """后台心跳主循环：启动先发一跳，有人看时按节奏发，通过事件等待而非 1 秒忙轮询，收到 stop 立刻发 bye 退出。"""
        self.sync_quota()
        self.beat()
        while not stop():
            kicked = self._kick.is_set()
            self._kick.clear()
            wait = 5.0
            if self.watched():
                now = time.time()
                with self._lock:
                    synced = self._synced
                    last_ntfy = self._last
                    last_cos = self._cos_last
                if now - synced >= QUOTA_SYNC_SEC:
                    self.sync_quota()
                every = self.interval()
                need = min(every, HB_KICK_GAP) if kicked else every
                since = now - last_ntfy
                stopped = self.quota.stops_beats()
                beat = not stopped and since >= need
                if beat:
                    self.beat()
                    left = float(every)
                elif stopped:
                    left = float(every)
                else:
                    left = float(every) - since
                if self.cos is not None:
                    with self._lock:
                        last_cos = self._cos_last
                    if not beat and (kicked or time.time() - last_cos >= HB_COS_SEC):
                        self.cos_beat()
                        with self._lock:
                            last_cos = self._cos_last
                    left = min(left, float(HB_COS_SEC) - (time.time() - last_cos))
                wait = max(1.0, float(int(left + 0.999)))
            timeout = max(0.01, wait * float(self._slice_s))
            self._kick.wait(timeout=timeout)
        self.bye()
