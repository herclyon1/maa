"""Push channels: 企业微信 self-built app (WeCom), 企业微信 group robot (WeComBot),
Server酱 (ServerChan), and the Notifier that routes each title to them.

Plain HTTP with urllib; no push library.
"""
from __future__ import annotations

import functools
import ipaddress
import json
import re
import logging
import random
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import http.client
from pathlib import Path
from ark_relay.core import texts
from ark_relay.core.config import Config, SERVER_TZ

log = logging.getLogger("ark.notify")

# 报警协议的 class 字段（随每条群报警抄给 COS 和 Mac，Mac 只认字段不认标题）：
#   fault  = 有东西坏了要人处理（默认；hold 字段说留不留机）；
#   notice = 要人知道、可能要处理，但不留机；
#   info   = 只通报，不算故障、不留机。
# 这张表是「不留机」的唯一出处：不在表里的 alert=True 群报警都是 fault 并留机。
_HOLD_EXEMPT: tuple[tuple[str, str], ...] = (
    (texts.SHUTDOWN_CANCELLED, "notice"),
    ("⚠️ 明日方舟理智不够", "notice"),
    (texts.CONFIG_FAILED, "notice"),
    (texts.ALARM_HOLD_EXPIRED, "info"),
    (texts.ALARM_SHUTDOWN_ABORTED, "notice"),
    (texts.ALARM_EARLY_SHUTDOWN, "notice"),
    ("🔁 鸣潮早班活跃没满", "info"),
    ("中途失败过，重试后成功", "notice"),
    ("失败过，补跑后走通了", "notice"),
)
_NOTE_TLS = threading.local()


def alarm_class(title: str) -> str:
    """'fault' | 'notice' | 'info' of a group alarm sent with alert=True (表见上)."""
    for pattern, cls in _HOLD_EXEMPT:
        if title.startswith(pattern) or (title.startswith("⚠️ ") and title.endswith(pattern)):
            return cls
    if title.startswith("⏸ ") and " 进不了游戏" in title:
        return "notice"
    if title.startswith(texts.KICKED_OFFLINE_PREFIX) and texts.KICKED_OFFLINE_SUFFIX in title:
        return "notice"
    return "fault"


def is_hold_exempt(title: str) -> bool:
    return alarm_class(title) != "fault"

_TIMEOUT = 20
_RETRIES = 3
# Exponential backoff with full jitter: before retry k (0-based) wait a random time
# in [0, min(_BACKOFF_CAP, _BACKOFF_BASE * 2**k)]
# (https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/).
_BACKOFF_BASE = 1.5  # seconds
_BACKOFF_CAP = 10.0  # seconds; _post runs on the caller's thread, so the total stays bounded
_rng = random.Random()  # module-level so a test can make the jitter deterministic
# 企业微信 errcode -1 「系统繁忙」: its error-code page says to retry later, at most
# 3 times (https://developer.work.weixin.qq.com/document/path/90313) - retried in
# _post like a transport failure, within _RETRIES (= 3).
_BUSY_CODE = -1


# 企业微信 access_token invalid / expired: drop the cached token, fetch a new one and resend once
# (https://developer.work.weixin.qq.com/document/path/90313).
_TOKEN_STALE = frozenset({40014, 42001})
# Secrets that ride in a URL's query (corpsecret, access_token, the robot's key): masked in any
# text that may reach a log line or a push.
_URL_SECRET = re.compile(r"((?:corpsecret|access_token|key)=)[^&\s'\"]+")


def _redact(text: object, *secrets: str) -> str:
    """`text` with URL query secrets and each of `secrets` (a Server酱 key in a URL path) masked."""
    out = _URL_SECRET.sub(r"\1***", str(text))
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out


def _backoff(attempt: int) -> float:
    """Full-jitter delay before retry `attempt` (0-based)."""
    return _rng.uniform(0.0, min(_BACKOFF_CAP, _BACKOFF_BASE * (2 ** attempt)))


class _Busy(Exception):
    """企业微信 errcode -1 (「系统繁忙」) inside _post's retry loop only."""


def _post(req: urllib.request.Request) -> dict:
    """POST with retries for transport failures and 企业微信's errcode -1.

    Nothing re-sends an alert whose push was dropped, so transport errors
    (timeouts, resets, unreadable replies) are retried up to _RETRIES times, with
    exponential full-jitter waits (_backoff).

    An HTTP status is an answer, not a transport failure (a 403 stays 403,
    errcode 60020 stays 60020): it is raised at once so the caller can try
    another endpoint or channel. The one answer retried is 企业微信's errcode -1
    「系统繁忙」, which its error-code page says to retry (at most 3 times).
    """
    last: Exception | None = None
    for attempt in range(_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("errcode") == _BUSY_CODE:
                raise _Busy(f"errcode -1 {data.get('errmsg', '')}".strip())
        except urllib.error.HTTPError:
            raise  # the server answered - retrying cannot change the answer
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError,
                OSError, json.JSONDecodeError, UnicodeDecodeError, _Busy) as exc:
            last = exc
            if attempt < _RETRIES - 1:
                delay = _backoff(attempt)
                # INFO: whether this is a fault is known only once the attempts are
                # over; a send that goes through on a later attempt is not pushed.
                log.info("推送传输失败（第 %d/%d 次），%.1fs 后重试: %s",
                         attempt + 1, _RETRIES, delay, exc)
                time.sleep(delay)
            continue
        if last is not None:
            # 瞬态传输重试成功：仅记 info（不进日报、不刷群）；若全部重试耗尽则会向上抛异常并直推企微群。
            log.info("推送传输前 %d 次没成，第 %d 次送到了: %s", attempt, attempt + 1, last)
        return data
    if isinstance(last, _Busy):
        # Busy every time: hand the caller the answer itself, so it reads as the
        # server's refusal (errcode -1) rather than an exception from in here.
        return {"errcode": _BUSY_CODE, "errmsg": str(last)}
    raise last if last else RuntimeError("推送失败，原因未知")


def _post_json(url: str, payload: dict) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _post(urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}))


def _post_form(url: str, fields: dict) -> dict:
    body = urllib.parse.urlencode(fields).encode("utf-8")
    return _post(urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}))


class WeCom:
    """企业微信自建应用. Plain text only (push.py --private).

    The caller's public IP must be in the app's trusted-IP list or every
    request comes back errcode=60020.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._token = ""
        self._token_expires = 0.0
        self._lock = threading.Lock()   # the token cache is shared by every thread that pushes

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.wecom_corpid and self.cfg.wecom_secret)

    def _access_token(self, stale: str = "") -> str:
        """The cached token, fetched again when it is past its time or equals `stale` (the one
        企业微信 just refused with 40014/42001; another thread may already have replaced it)."""
        with self._lock:
            if stale and self._token == stale:
                self._token = ""
            if self._token and time.time() < self._token_expires:
                return self._token
            url = (
                "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
                f"?corpid={self.cfg.wecom_corpid}&corpsecret={self.cfg.wecom_secret}"
            )
            try:
                data = _post(urllib.request.Request(url))     # GET (no body), with _post's retries
            except Exception as exc:  # noqa: BLE001 - re-raised with the secret masked
                raise RuntimeError(_redact(f"gettoken 失败: {exc}", self.cfg.wecom_secret)) from None
            if data.get("errcode") != 0:
                raise RuntimeError(_redact(f"gettoken 失败: {data.get('errcode')} {data.get('errmsg')}",
                                           self.cfg.wecom_secret))
            self._token = data["access_token"]
            # Tokens last 7200s; refresh a little early.
            self._token_expires = time.time() + int(data.get("expires_in", 7200)) - 300
            return self._token

    # 企业微信 text messages are capped at 2048 BYTES (not characters) and the API
    # truncates silently past that, so long text is split on line boundaries.
    _LIMIT = 1800  # leave room for the "(1/3)" marker

    @staticmethod
    def _pack(pieces, limit: int, sep: str) -> list[str]:
        """Greedy: `pieces` joined by `sep` into runs of at most `limit` UTF-8 bytes, each
        piece counted with one separator; a piece itself is never cut here."""
        out, cur, size = [], [], 0
        for piece in pieces:
            n = len(piece.encode("utf-8")) + len(sep)
            if cur and size + n > limit:
                out.append(sep.join(cur))
                cur, size = [], 0
            cur.append(piece)
            size += n
        if cur:
            out.append(sep.join(cur))
        return out

    @classmethod
    def _hard_wrap(cls, line: str, limit: int) -> list[str]:
        """Break one over-limit line at character boundaries, by UTF-8 bytes.

        The app API truncates silently past its byte cap and the bot API rejects
        the whole message, so a line over the cap is cut.
        """
        return cls._pack(line, limit, "") or [""]

    @classmethod
    def _split(cls, text: str, limit: int = _LIMIT) -> list[str]:
        if len(text.encode("utf-8")) <= limit:
            return [text]
        lines: list[str] = []
        for line in text.split("\n"):
            if len(line.encode("utf-8")) > limit:
                lines.extend(cls._hard_wrap(line, limit))
            else:
                lines.append(line)
        parts = cls._pack(lines, limit, "\n")
        total = len(parts)
        return [f"（{i}/{total}）\n{p}" for i, p in enumerate(parts, 1)]

    def _message(self, msgtype: str, content: dict, failed: str) -> None:
        """POST one message/send call; raise RuntimeError("<failed>: errcode errmsg") on refusal.

        A token 企业微信 calls invalid or expired (40014/42001) is fetched again and the message
        sent once more; secrets in the URL never reach the error text."""
        payload = {
            "touser": self.cfg.wecom_touser,
            "msgtype": msgtype,
            "agentid": int(self.cfg.wecom_agentid),
            msgtype: content,
        }
        stale = ""
        for attempt in range(2):
            token = self._access_token(stale)
            try:
                r = _post_json("https://qyapi.weixin.qq.com/cgi-bin/message/send"
                               f"?access_token={token}", payload)
            except Exception as exc:  # noqa: BLE001 - re-raised with the token masked
                raise RuntimeError(_redact(f"{failed}: {exc}", token)) from None
            code = r.get("errcode")
            if code == 0:
                return
            if code in _TOKEN_STALE and attempt == 0:
                log.info("企业微信 access_token 失效（%s），重取后重发一次", code)
                stale = token
                continue
            raise RuntimeError(_redact(f"{failed}: {code} {r.get('errmsg')}", token))

    def _send_one(self, text: str) -> None:
        self._message("text", {"content": text}, "企业微信发送失败")

    def send_text(self, text: str) -> None:
        for i, part in enumerate(self._split(text)):
            if i:
                time.sleep(0.4)  # keep the parts in order on the client
            self._send_one(part)


_WECOM_IMAGE_LIMIT = 1_800_000   # official cap is 2MB; leave room for the fields around the base64


def _image_bytes_for_wecom(path: Path, limit: int = _WECOM_IMAGE_LIMIT) -> bytes:
    """Read the image; if it is over the cap, shrink it to JPEG with Pillow.

    A 1920x1080 game screenshot in PNG is routinely 2.3MB.
    """
    raw = path.read_bytes()
    if len(raw) <= limit and path.suffix.lower() in (".png", ".jpg", ".jpeg"):
        return raw
    from io import BytesIO  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    img = Image.open(BytesIO(raw)).convert("RGB")
    width = 1280
    for quality in (85, 75, 60):
        im = img if img.width <= width else img.resize(
            (width, round(img.height * width / img.width)))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        if buf.tell() <= limit:
            return buf.getvalue()
        width = 960
    return buf.getvalue()


# A line carrying a link the reader needs (the evidence bundle, a log): kept by WeComBot._cap.
_LINK_LINE = re.compile(r"证据包[：:]|日志[：:]\s*https?://|https?://")


class WeComBot:
    """企业微信群机器人 - a webhook, with no trusted-IP list.

    The self-built app authenticates by the caller's IP (errcode 60020 when the
    IP is not in its trusted list); both machines have changing public IPs. The
    group robot authenticates by the key in its URL, so the URL is a secret: it
    is in the machine's .env and the Mac's ~/.config/ark/push.env, not in this
    repo. It posts into a group chat and is capped at 20 messages per minute.
    """

    # Plain text, not markdown: the group is a WeChat group and WeChat shows a
    # robot's markdown as 「暂不支持此消息类型」. The text cap is 2048 bytes.
    _LIMIT = 1800
    MAX_PARTS = 3

    def __init__(self, cfg: Config):
        self.url = cfg.wecom_bot_url

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @classmethod
    def _cap(cls, text: str) -> str:
        """`text` cut to what fits in MAX_PARTS parts (split numbering included), ending with a
        note of how much was left out; unchanged when it fits."""
        if len(WeCom._split(text, cls._LIMIT)) <= cls.MAX_PARTS:
            return text
        budget = cls._LIMIT * cls.MAX_PARTS - 400     # room for the 「（i/N）」 prefixes and the note
        lines = text.split("\n")
        tail_idx = [i for i, ln in enumerate(lines) if _LINK_LINE.search(ln)][-3:]
        tail = [lines[i] for i in tail_idx]
        tail_size = sum(len(ln.encode("utf-8")) + 1 for ln in tail)
        if tail_size > budget // 4:
            tail, tail_idx, tail_size = [], [], 0
        budget -= tail_size
        lines = [ln for i, ln in enumerate(lines) if i not in set(tail_idx)]
        kept, size = [], 0
        for line in lines:
            n = len(line.encode("utf-8")) + 1
            if size + n > budget:
                if not kept:                            # one huge first line: cut inside it
                    kept.append(line.encode("utf-8")[:budget].decode("utf-8", "ignore"))
                break
            kept.append(line)
            size += n
        # INFO: the message itself says it was cut; a WARNING here would push one more group
        # alarm (errwatch) for every long message.
        log.info("群机器人：一条消息 %d 字节、要切成 %d 段，只发前 %d 段：%s",
                    len(text.encode("utf-8")), len(WeCom._split(text, cls._LIMIT)), cls.MAX_PARTS,
                    text.split("\n", 1)[0][:80])
        return "\n".join(kept) + "\n（中间还有很长一段没发，免得刷屏）" + "".join("\n" + ln for ln in tail) \
            if tail else "\n".join(kept) + "\n（后面还有很长一段没发，免得刷屏）"

    def _send(self, payload: dict, failed: str) -> None:
        """POST one robot message; raise RuntimeError("<failed>: errcode errmsg") on refusal."""
        data = _post_json(self.url, payload)
        if data.get("errcode") != 0:
            raise RuntimeError(_redact(f"{failed}: {data.get('errcode')} {data.get('errmsg')}"))

    def send_text(self, text: str) -> None:
        for part in WeCom._split(self._cap(text), self._LIMIT):
            self._send({
                "msgtype": "text", "text": {"content": part},
            }, "群机器人发送失败")

    def send_image(self, path: Path) -> None:
        """A group robot image message: base64 + md5; official cap 2MB, jpg/png."""
        import base64  # noqa: PLC0415
        import hashlib  # noqa: PLC0415
        raw = _image_bytes_for_wecom(Path(path))
        self._send({
            "msgtype": "image",
            "image": {"base64": base64.b64encode(raw).decode("ascii"),
                      "md5": hashlib.md5(raw).hexdigest()},
        }, "群机器人发图失败")


class ServerChan:
    """Server酱. `sctp...` = Server酱³, `SCT...` = Turbo - different endpoints.

    A 0 return code only means the API accepted the message. It does NOT mean
    it was delivered: if the account's message channel is misconfigured the
    message silently goes nowhere.
    """

    def __init__(self, cfg: Config):
        self.key = cfg.serverchan_key

    @property
    def enabled(self) -> bool:
        return bool(self.key)

    def _endpoints(self) -> list[str]:
        """Both known Server酱 endpoints, most likely first.

        `sctp...` keys are Server酱³ and are documented to use a per-uid host,
        but the legacy sctapi host also accepts them - and is what AUTO-MAS
        itself uses successfully with this key. Try both rather than guess.
        """
        urls = [f"https://sctapi.ftqq.com/{self.key}.send"]
        if self.key.startswith("sctp"):
            uid = self.key[4:].split("t", 1)[0]
            if uid.isdigit():
                urls.append(f"https://{uid}.push.ft07.com/send/{self.key}.send")
        return urls

    def send_text(self, title: str, body: str = "") -> None:
        # Server酱 renders Markdown; a blank line keeps line breaks intact.
        payload = {"title": title[:100], "desp": body.replace("\n", "\n\n")}
        errors = []
        for url in self._endpoints():
            try:
                r = _post_form(url, payload)
            except Exception as exc:  # noqa: BLE001 - try the next endpoint
                errors.append(_redact(f"{url.split('/')[2]}: {exc}", self.key))
                continue
            code = r.get("code", r.get("errno"))
            if code == 0:
                # A 0 here only means accepted, NOT delivered: if the account's
                # message channel is misconfigured it silently goes nowhere.
                if errors:
                    # 主推送地址拒绝、靠备用地址送达属于真实通道故障，必须直推企微群暴露问题，绝不压出群或塞进日报。
                    log.warning("Server酱 前面的地址没送到（%s），换 %s 送到了", "；".join(errors),
                                url.split("/")[2])
                return
            errors.append(_redact(f"{url.split('/')[2]}: {r}", self.key))
        raise RuntimeError("Server酱 发送失败 -> " + "；".join(errors))


# Three channels, three jobs (docs/NOTIFICATIONS.md has the full title -> route table):
#
#   企业微信群机器人  real alarms only. Sent from the Mac and never from here:
#                    「总统令第 N 条」 (scripts/mac/push.py --decree)
#   Server酱          the daily report and every other notification that means
#                    something
#   企业微信自建应用   (the private chat) never from here - only text the user
#                    dictates by hand (push.py --private)
#
# Fallbacks: the group falls back to Server酱 when the robot refuses; the daily
# report falls back to the group (split into parts) when Server酱 refuses; info
# that Server酱 refuses is returned as undelivered, never escalated.
_GROUP_ORDER = ("企业微信机器人", "Server酱")
_DAILY_ORDER = ("Server酱", "企业微信机器人")
_INFO_ORDER = ("Server酱",)
_ORDERS = {"group": _GROUP_ORDER, "daily": _DAILY_ORDER, "info": _INFO_ORDER}

# Titles already shown by the daily report or the phone page are logged, not
# pushed, and count as delivered - unless the caller says alert=True (route_of
# checks that first). docs/NOTIFICATIONS.md has the reason for each;
# test_notify_routing.py pins it.
_LOG_ONLY_PREFIXES = (
    "🔄 中继已更新",            # every deploy; the phone page shows the version
    "🗓️ 周常",                  # weekly gate closed/reopened; the phone page shows it
    "⏭️ 跳过模式",              # acknowledgement of a phone order
    "🛑 已停一切",              # acknowledgement of the phone's estop
    "📱 配置已修改",             # acknowledgement of a phone order
    "⚙️ 配置已更新",             # texts.INBOX_APPLIED: our own order.sh batch, all through (a ✗ is 📱 配置没改成)
    "🗂️ 证据包已送出机器",       # bookkeeping behind a failure the alarm already reported
    # 首趟采集失败后的补跑结果不再压入 log-only 黑洞，一律走 alert=True 直推企微群暴露原故障。
    # Failures are never on this list. texts.COLLECT_RETRY_START is not sent at
    # all (collect_retry.maybe_run): the retry's outcome is.
    "🩹 OK-WW 补丁",            # all patches bound - the healthy case; ⚠️ variant still goes out
    "🥚 开始刷声骸",            # acknowledgement of a phone order; 收工 still goes out
    "✅ ",                      # any successful phone-order acknowledgement (the page shows it)
)
# Only successes and acknowledgements are on the list above; every failure goes
# to the group, every time (docs/NOTIFICATIONS.md, the 🩺 row).


def _say_delivered(route: str, delivered: "list[str]", title: str) -> None:
    """One INFO line per delivered send: which route it took and which channel took it."""
    log.info("推送已送到：%s 路，%s 收下 ｜ %s", route, "、".join(delivered), title)


def route_of(title: str, *, alert: bool = False, daily: bool = False) -> str:
    """'group' | 'daily' | 'info' | 'log' for a title. Pure, so the doc table can be checked against it."""
    if daily:
        return "daily"
    if alert:            # a real alarm is never swallowed by a log-only prefix
        return "group"
    if title.startswith(_LOG_ONLY_PREFIXES):
        return "log"
    return "info"


class Notifier:
    """Fan out to every configured channel; one failure must not silence the rest.

    **Delivered means at least one channel accepted it.** The caller holds
    undelivered messages on disk and retries them every poll cycle, and shutdown
    waits for that queue to drain, so a partial failure is not reported as a
    total one.

    A channel that refused a send another channel took is announced as its own
    alarm (_announce_outage), on every such send. 企业微信's app channel refuses
    every call from an IP outside its trusted list (errcode 60020), and both
    machines' public IPs change.
    """

    def __init__(self, cfg: Config):
        self.wecom = WeCom(cfg)
        self.wecom_bot = WeComBot(cfg)
        self.serverchan = ServerChan(cfg)
        self._state_dir = Path(cfg.state_dir)
        self._busy = threading.local()   # _announcing, per thread (see the property)
        self._cfg = cfg
        self._alerts = None       # alertlog.AlertLog, made on first use
        self._mac = None          # macpush.MacPush, made on first use
        self._last = threading.local()   # what the last send on this thread reached

    @property
    def _announcing(self) -> bool:
        """This thread is sending an outage notice (its own sends must not announce again)."""
        return getattr(self._busy, "announcing", False)

    @_announcing.setter
    def _announcing(self, value: bool) -> None:  # deadcode: allow (property setter)
        self._busy.announcing = value

    def went_to_group(self) -> bool:
        """Whether the last send / send_group on this thread was taken by the group robot.

        errwatch.group_pushed asks this: a log line repeating an alarm is kept out
        of the group only when that alarm really reached the group, not when it
        fell back to Server酱."""
        return "企业微信机器人" in getattr(self._last, "delivered", ())

    # ---------- the copy of every group alarm (alertlog.py) ----------

    def alert_log(self):
        if self._alerts is None:
            from ark_relay.features import errwatch as alertlog  # noqa: PLC0415
            self._alerts = alertlog.for_config(self._cfg)
        return self._alerts

    def mac_push(self):
        if self._mac is None:
            self._mac = for_config(self._cfg)
        return self._mac

    def _copy_alarm(self, title: str, body: str, delivered: "list[str] | tuple" = (), *,
                    kind: "dict | None" = None) -> None:
        """Keep a delivered group alarm in COS alerts/<day>.jsonl (alertlog.py) and
        POST the same row to the Mac (macpush.py).

        The network parts run on threads of their own; never raises. Only delivered
        alarms are copied: an undelivered one is retried by its caller every tick.
        One `now` for both, so the Mac gets the very row COS has. `delivered` (the
        channels _fan_out reports as having taken it) becomes the row's channel.
        `kind`：报警协议的 class / hold / fault_id（errwatch.row）。"""
        from datetime import datetime, timezone  # noqa: PLC0415
        now = datetime.now(timezone.utc)
        version = ""
        channel = "、".join(delivered)
        kind = kind or {}
        try:
            version = str(self._store().get("versions", "code") or "")
            self.alert_log().copy(title, body, version, now, channel, **kind)
        except Exception:   # the copy must never break the alarm path
            log.warning("报警没能抄一份到本地/COS", exc_info=True)
        try:
            from ark_relay.features import errwatch as alertlog  # noqa: PLC0415
            self.mac_push().push(alertlog.row(title, body, version, now, channel, **kind))
        except Exception:   # nor may the push to the Mac
            log.warning("报警没能直送 Mac", exc_info=True)

    def _store(self):
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415 - avoids an import cycle
        return StateStore(self._state_dir)

    def _enabled(self) -> list[tuple[str, object]]:
        return [(n, c) for n, c in (
            ("企业微信", self.wecom),
            ("企业微信机器人", self.wecom_bot),
            ("Server酱", self.serverchan),
        ) if c.enabled]

    @property
    def channels(self) -> list[str]:
        return [n for n, _ in self._enabled()]

    def _fan_out(self, title: str, body: str, *,
                 order: tuple[str, ...] | None = None,
                 stop_on_first: bool = False,
                 ) -> tuple[list[str], dict[str, str]]:
        """Try channels in `order`. -> (delivered names, {name: error})

        `stop_on_first` returns as soon as one channel accepts; the later ones
        are not attempted, so one message lands on the phone once.
        """
        delivered: list[str] = []
        failed: dict[str, str] = {}
        joined = f"{title}\n\n{body}" if body else title
        attempts = {
            "企业微信": (self.wecom, lambda: self.wecom.send_text(joined)),
            "企业微信机器人": (self.wecom_bot,
                        lambda: self.wecom_bot.send_text(joined)),
            "Server酱": (self.serverchan,
                        lambda: self.serverchan.send_text(title, body)),
        }
        for name in (order or _GROUP_ORDER):
            channel, call = attempts[name]
            if not channel.enabled:
                continue
            try:
                call()
            except Exception as exc:  # noqa: BLE001 - report, never crash the loop
                # Not logged here: the caller says it once per send - in the
                # outage notice's line (send -> _announce_outage), or in the
                # 「一条渠道都没送到」 / 「群通知没送到」 ERROR when nothing took it.
                failed[name] = str(exc)
            else:
                delivered.append(name)
                if stop_on_first:
                    break
        return delivered, failed

    def note_alarm(self, title: str) -> None:
        """Hold shutdown on any non-exempt group alarm; never raises, never re-enters."""
        if getattr(_NOTE_TLS, "busy", False):
            return
        _NOTE_TLS.busy = True
        try:
            from datetime import datetime  # noqa: PLC0415
            from ark_relay.core import statestore  # noqa: PLC0415
            from ark_relay.features import errwatch, modes, shutdown  # noqa: PLC0415

            if shutdown.in_abort_error():
                return
            if errwatch.os_shutdown() or errwatch.system_shutting_down():
                return
            if threading.current_thread().name.startswith(errwatch.PUSH_THREAD):
                return
            if is_hold_exempt(title):
                return
            evt_now = datetime.now(SERVER_TZ)
            if modes.in_preboot_blackout(evt_now):
                return
            sd = self._state_dir
            if statestore.in_store_write():
                boot_dt = shutdown._boot_time(None, evt_now)
                boot_iso = boot_dt.isoformat(timespec="seconds") if boot_dt else ""

                def _deferred() -> None:
                    if getattr(_NOTE_TLS, "busy", False):
                        return
                    _NOTE_TLS.busy = True
                    try:
                        if modes.set_alarm_hold(sd, title, now=evt_now, at=evt_now,
                                                external=False, boot_at=boot_iso):
                            shutdown.on_alarm_hold()
                    except Exception as exc:  # 写盘失败绝不能静默吞错放行关机
                        # 记录错误日志并立刻启用内存级 fail-closed 留机标志，阻止后续自动关机
                        log.error("故障留机锁后台写盘失败（已启用内存级留机保护，禁止自动关机）：%s ｜ %s",
                                  title, exc, exc_info=True)
                        modes.set_memory_alarm_hold(sd, title, now=evt_now)
                        try:
                            shutdown.on_alarm_hold()
                        except Exception as hold_exc:
                            log.error("通知关机看门模块进入留机态失败：%s", hold_exc, exc_info=True)
                    finally:
                        _NOTE_TLS.busy = False

                threading.Thread(target=_deferred, name="ark-alarm-hold", daemon=True).start()
                return
            if modes.set_alarm_hold(sd, title, at=evt_now, external=False):
                shutdown.on_alarm_hold()
        except Exception as exc:  # 不中断发群报警，但必须报错并置内存级 fail-closed 留机保护
            log.error("故障留机锁写盘失败（已启用内存级留机保护，禁止自动关机）：%s ｜ %s",
                      title, exc, exc_info=True)
            try:
                from ark_relay.features import modes as _modes, shutdown as _sd  # noqa: PLC0415
                _modes.set_memory_alarm_hold(self._state_dir, title)
                _sd.on_alarm_hold()
            except Exception as hold_exc:
                log.error("启用内存级故障留机保护失败：%s", hold_exc, exc_info=True)
        finally:
            _NOTE_TLS.busy = False

    def _wechat_locked(self, title: str, body: str = "", kind: "dict | None" = None) -> bool:
        """WeChat pushing hard-locked (features/hardlock.py, kind "wechat"): nothing goes to 企业微信 or
        Server酱; the title is logged instead and the caller is told it was handled, so nothing retries.
        锁的只是微信：报警（kind 给了）照样抄到 COS、直送 Mac，交到修的人手上；读不出锁状态也按上锁算，
        所以这条不能连报警一起吞（不然「硬锁状态库读取失败」本身也没人知道）。"""
        from ark_relay.features import hardlock  # noqa: PLC0415 - avoids an import cycle
        if not hardlock.active(self._state_dir, "wechat"):
            return False
        self._last.delivered = ()
        log.info("🔒 硬锁中：微信推送没发（企业微信群/Server酱/企业微信应用）：%s", str(title)[:200])
        if kind is not None:
            self._copy_alarm(title, body, (), kind=kind)
        return True

    def send(self, title: str, body: str, *, alert: bool = False, daily: bool = False,
             kind: "dict | None" = None) -> list[str]:
        """Returns failures only when the message reached nobody.

        An empty list means the caller may consider the message delivered and
        stop holding it. A non-empty list means every channel refused it.

        `alert=True` (a real alarm someone has to act on) goes to the group
        robot; `daily=True` (the day's report) and everything else go to
        Server酱 (see the orders above).
        """
        self._last.delivered = ()
        route = route_of(title, alert=alert, daily=daily)
        if alert is True and route == "group":
            self.note_alarm(title)
        cls = alarm_class(title)
        if self._wechat_locked(title, body, (kind or {"cls": cls, "hold": cls == "fault"}) if route == "group" else None):
            return []
        if route == "log":
            log.info("不推送（日报或手机页已有）：%s ｜ %s", title, body.replace("\n", " ")[:200])
            return []
        delivered, failed = self._fan_out(title, body, order=_ORDERS[route], stop_on_first=True)
        self._last.delivered = tuple(delivered)
        if not delivered:
            # `or [...]`: with no channel configured `failed` is empty, and an
            # empty list would tell the caller "delivered". (Config.validate
            # refuses to start without a channel.)
            errs = ([f"{n}: {e}" for n, e in failed.items()]
                    or ["一个通知渠道都没有配，这条消息没有任何人收到"])
            # Many call sites ignore the return value, so "nobody received
            # this" is logged as an ERROR here.
            log.error("通知一条渠道都没送到：%s ｜ 标题：%s", "；".join(errs), title)
            return errs
        _say_delivered(route, delivered, title)
        if route == "group":
            self._copy_alarm(title, body, delivered, kind=kind or {"cls": cls, "hold": cls == "fault"})
        if failed and not self._announcing:
            self._announce_outage(failed, delivered)
        elif failed:
            for name, err in failed.items():
                log.warning("%s推送失败: %s", name, err)
        return []

    def send_group(self, title: str, body: str, *, kind: "dict | None" = None) -> list[str]:
        """Send via the 企业微信 group robot only.

        The group gets a heads-up the day before a banner goes live; other
        notifications go to Server酱. So this does not go through `send()`: an info
        title routes to `_INFO_ORDER`, which is Server酱 only.
        `kind`：抄给 COS/Mac 的报警协议字段；不给或 cls=="info"（预告、通报、无音区产出）仅发企微群，
        不抄 COS 报警信箱也不唤醒 Mac AI；errwatch 推故障（fault）或显式 notice 时才抄送并唤醒 Mac。
        """
        alarm_kind = kind if (kind and kind.get("cls") != "info") else None
        if self._wechat_locked(title, body, alarm_kind):
            return []
        delivered, failed = self._fan_out(title, body,
                                          order=("企业微信机器人",),
                                          stop_on_first=True)
        self._last.delivered = tuple(delivered)
        if delivered:
            _say_delivered("group", delivered, title)
            if alarm_kind is not None:
                self._copy_alarm(title, body, delivered, kind=alarm_kind)
            return []
        errs = [f"{n}: {e}" for n, e in failed.items()] or ["企业微信机器人没开"]
        log.error("群通知没送到：%s ｜ 标题：%s", "；".join(errs), title)
        return errs

    def _announce_outage(self, failed: dict[str, str], delivered: list[str]) -> None:
        """Report each channel that refused this send as its own alarm, via the
        channels still alive - on every send it refused."""
        if not failed:
            return
        lines = []
        for name, err in failed.items():
            lines.append(f"· {name}：{err}")
        lines += [
            "",
            f"刚才那条消息已通过 {'、'.join(delivered)} 送达，没有丢。",
            "但这条通道在修好之前一直是坏的。",
        ]
        self._announcing = True
        title = f"🔌 推送通道故障：{'、'.join(failed)}"
        try:
            self.note_alarm(title)
            # Announce via the channels still alive in _GROUP_ORDER, stopping once one accepts.
            alive = tuple(n for n in _GROUP_ORDER if n not in failed) or _GROUP_ORDER
            sent, _ = self._fan_out(title, "\n".join(lines), order=alive, stop_on_first=True)
        finally:
            self._announcing = False
        if sent:
            _say_delivered("group", sent, title)
            self._copy_alarm(title, "\n".join(lines), sent, kind={"cls": "fault", "hold": True})
        # The log line for each refusal. When the notice above reached the group
        # robot, errwatch does not push the line again (one fault, one push: this send).
        from ark_relay.features import errwatch  # noqa: PLC0415
        extra = {errwatch.PUSHED: True} if "企业微信机器人" in sent else {}
        for name, err in failed.items():
            log.warning("%s推送失败: %s", name, err, extra=extra)

    def send_group_image(self, path: Path) -> list[str]:
        """Send an image via the group robot. The self-built-app route needs an
        IP allowlist (60020); this one does not."""
        if self._wechat_locked(f"图片 {Path(path).name}"):
            return []
        if not self.wecom_bot.enabled:
            return ["群机器人未配置"]
        try:
            self.wecom_bot.send_image(Path(path))
        except Exception as exc:  # noqa: BLE001
            log.warning("群机器人发图失败: %s", exc)
            return [str(exc)]
        _say_delivered("group", ["企业微信机器人"], f"图片 {Path(path).name}")
        return []


ATTEMPTS = _RETRIES


_log_netretry = logging.getLogger("ark.netretry")

GATEWAY = frozenset({502, 503, 504})
# The pause between attempts goes through here, looked up at each call: the tests' door
# (they set it to a no-op instead of patching time.sleep for every module).
_sleep = time.sleep


def transient(exc: BaseException) -> bool:
    """`exc` is the network cutting a request short, worth another try (the module docstring)."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in GATEWAY
    return isinstance(exc, (TimeoutError, http.client.IncompleteRead, http.client.BadStatusLine,
                            ConnectionError, urllib.error.URLError))


def call(fn, what: str, limit: float, *, detail: str = "", clock=None, sleep=None):
    """fn(seconds) -> its result: the first attempt gets `limit`, each later one what is left
    of it. A transient failure is tried again while time is left after the pause; anything
    else, the last attempt's failure, or no time left raises. `what` names the request in
    plain words (transient retries log INFO only; exhausted retries raise and alert the group); `detail`
    (a key, a URL) and the first failure go on its second line. `clock` / `sleep` (default
    time.monotonic / the module's _sleep, looked up at call time) are the tests' doors."""
    clock = clock or time.monotonic
    sleep = sleep or _sleep
    start = clock()
    first = ""
    left = limit
    for attempt in range(ATTEMPTS):
        try:
            got = fn(limit if attempt == 0 else left)
        except Exception as exc:
            pause = _backoff(attempt)
            if (not transient(exc) or attempt + 1 >= ATTEMPTS
                    or limit - (clock() - start) - pause <= 0):
                raise
            first = first or f"{type(exc).__name__}: {exc}"
            _log_netretry.info("%s 第 %d 次没成（%s: %s），%.1f 秒后再试：%s", what, attempt + 1, type(exc).__name__, exc,
                     pause, detail)
            sleep(pause)
            left = limit - (clock() - start)
            if left <= 0:
                raise
            continue
        if attempt:
            # 瞬态网络重试成功：仅记 info（绝不进日报）；重试耗尽时向上抛异常，由调用方直推企微群。
            _log_netretry.info("%s第一次没成，第 %d 次成了\n%s 第一次：%s", what, attempt + 1, detail, first)
        return got
    raise RuntimeError("unreachable")


_REAL_URLOPEN = urllib.request.urlopen


def is_real_urlopen(fn) -> bool:
    """判断 opener 是否为标准库原版 urllib.request.urlopen（含 functools.partial/__wrapped__ 包装与 OpenerDirector.open）。

    即便在单测替换后才首次导入本模块也不误认桩函数，同时防止 partial/装饰器绕过
    open_domestic_url 的 httpx 国内白名单逐跳重定向护栏。
    """
    seen: set[int] = set()
    cur = fn
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, functools.partial):
            cur = cur.func
            continue
        wrapped = getattr(cur, "__wrapped__", None)
        if wrapped is not None and wrapped is not cur:
            cur = wrapped
            continue
        break
    if cur is None:
        return False
    mod = getattr(cur, "__module__", "")
    qual = getattr(cur, "__qualname__", "")
    return mod == "urllib.request" and qual in ("urlopen", "OpenerDirector.open")


def response_peer_ip(resp) -> str:
    """读取已打开 HTTP 响应（urllib 或 httpx 包装对象）的对端 IP；拿不到时返回 ''。"""
    direct = getattr(resp, "peer_ip", "")
    if isinstance(direct, str) and direct:
        return direct
    sock = getattr(resp, "_sock", None)
    if sock is None:
        sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    if sock is None:
        return ""
    try:
        peer = sock.getpeername()
        return str(peer[0]) if peer else ""
    except OSError:
        return ""


def resolve_ips(url: str) -> list[str]:
    """Distinct TCP IPs for `url`'s host (empty for IP literals or proxied schemes)."""
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return []
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return []
    except ValueError:
        pass
    proxies = urllib.request.getproxies()
    if (proxies.get(scheme) or proxies.get("all")) and not urllib.request.proxy_bypass(host):
        return []
    port = parts.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for _, _, _, _, sa in infos:
        ip = str(sa[0])
        if ip and ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out


def next_cdn_ip(url: str, tried_ips: set[str], peer_ip: str, pin_ip: str, *,
                opener=None, resolve=None) -> str:
    """Record a failed edge IP in `tried_ips` and return another resolved IP, else ''."""
    if opener is not None and not is_real_urlopen(opener):
        return ""
    ips = (resolve or resolve_ips)(url)
    if len(ips) < 2:
        return ""
    if pin_ip:
        tried_ips.add(pin_ip)
    if peer_ip:
        tried_ips.add(peer_ip)
    if not pin_ip and (not peer_ip or peer_ip not in ips):
        tried_ips.add(ips[0])
    for ip in ips:
        if ip not in tried_ips:
            return ip
    return ""


def cdn_read(url, read, *, log, pause, sleep, opener, attempts=2, pin="", until=None, prefix=""):
    """同一请求只在传输层重试。确有另一地址才加第三次；业务拒绝、格式错误原样抛出。"""
    tried, first = set(), ""
    cap = max(1, attempts)
    for i in range(max(cap, 3)):
        peer = [""]
        try:
            return read(pin, peer), pin, first
        except Exception as exc:
            if (cap == 1 or i + 1 >= max(cap, 3) or not transient(exc)
                    or (until is not None and until - time.monotonic() <= pause)):
                raise
            alt = next_cdn_ip(url, tried, peer[0] or response_peer_ip(exc), pin, opener=opener)
            if (not alt and i + 1 >= cap) or (until is not None and until - time.monotonic() <= pause):
                raise
            if isinstance(exc, urllib.error.HTTPError):
                reason = f"回了 {exc.code}"
                exc.close()
            else:
                reason = f"没响应（{type(exc).__name__}: {exc}）"
            first = first or reason
            pin = alt
            log.info("%s %s，%.1f 秒后再读一次%s", prefix + url.split("?", 1)[0], reason, pause,
                     f"（换地址 {pin}）" if pin else "")
            sleep(pause)


# --- 群报警同步直送 Mac 与离线队列（合并自原 macpush.py） ---
_mac_log = logging.getLogger("ark.macpush")
TIMEOUT = 3.0
QUEUE_FILE = "mac-push-queue.json"
MAX_QUEUE = 500
_RETRY_4XX = (408, 429)          # "try later" answers, kept like a timeout


class MacPush:
    """The on-disk queue of rows for the Mac and the sender that drains it.

    `post(row) -> (verdict, why)` sends one row; verdict is "ok", "drop" (refused
    for good) or "retry". Tests pass a fake; production POSTs over HTTP.
    """

    def __init__(self, state_dir, url: str, timeout: float = TIMEOUT, post=None):
        self.url = str(url or "").strip()
        self.enabled = bool(self.url)
        self._path = Path(state_dir) / QUEUE_FILE
        self._timeout = timeout
        self._post = post or self._http_post
        self._lock = threading.Lock()
        self._busy = False           # a drain is running
        self._again = False          # a row came in while it ran: go round once more
        self._ok = True              # the last attempt reached the Mac
        self._load_failed = False    # True when startup read hit OSError; never clobber disk queue
        self._queue: list[dict] = self._load()

    def pending(self) -> list[dict]:
        with self._lock:
            return list(self._queue)

    # ---------- the queue on disk ----------

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError as exc:
            aside = self._path.with_name(f"{self._path.stem}.corrupt-{int(time.time())}{self._path.suffix}")
            try:
                self._path.replace(aside)
            except OSError:
                aside = self._path
            _mac_log.warning("%s 坏了读不出来（%s），里面没送到 Mac 的报警丢了；原文件留在 %s",
                        QUEUE_FILE, type(exc).__name__, aside.name)
            return []
        except OSError as exc:
            self._load_failed = True
            _mac_log.debug("%s 读不出来（%s: %s），暂不覆写磁盘队列以免丢掉未送出的报警",
                      QUEUE_FILE, type(exc).__name__, exc)
            _mac_log.warning("本地待发报警队列读不出来，暂不覆写磁盘队列以免丢掉未送出的报警", exc_info=True)
            return []
        self._load_failed = False
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    def _save(self) -> None:
        """Write the queue (called with the lock held)."""
        from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
        if self._load_failed:
            # 启动时磁盘队列可读失败，先重试读回并合并旧队列；若仍不可读绝不 unlink/覆盖原文件。
            try:
                raw = self._path.read_text(encoding="utf-8")
            except FileNotFoundError:
                self._load_failed = False
            except OSError as exc:
                _mac_log.debug("%s 仍读不出来（%s: %s），跳过写回以免覆写未送出的报警",
                          QUEUE_FILE, type(exc).__name__, exc)
                _mac_log.warning("本地待发报警队列仍读不出来，跳过写回以免覆写未送出的报警", exc_info=True)
                return
            else:
                try:
                    old = json.loads(raw)
                except ValueError:
                    old = []
                if isinstance(old, list):
                    merged = [x for x in old if isinstance(x, dict)] + list(self._queue)
                    self._queue = merged[-MAX_QUEUE:]
                self._load_failed = False
        if not self._queue:
            self._path.unlink(missing_ok=True)
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path, json.dumps(self._queue, ensure_ascii=False))

    def add(self, row: dict) -> None:
        """Queue one row (no network)."""
        if not self.enabled:
            return
        with self._lock:
            self._queue.append(dict(row))
            del self._queue[:-MAX_QUEUE]
            self._save()

    # ---------- sending ----------

    def _http_post(self, row: dict) -> tuple[str, str]:
        data = json.dumps(row, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code not in _RETRY_4XX:
                return "drop", f"HTTP {exc.code}"
            return "retry", f"HTTP {exc.code}"
        except (OSError, http.client.HTTPException) as exc:   # refused, timeout, reset
            return "retry", f"{type(exc).__name__}: {exc}"
        return "ok", ""

    def _drain(self) -> int:
        """Send the queue oldest first until it is empty or the Mac cannot be reached. -> rows left."""
        sent = 0
        while True:
            with self._lock:
                if not self._queue:
                    break
                head = self._queue[0]
            verdict, why = self._post(head)
            if verdict == "retry":
                with self._lock:
                    left = len(self._queue)
                if self._ok:
                    _mac_log.info("报警直送 Mac 没送到（%s），%d 条留着，下一条报警或下次开机再补", why, left)
                self._ok = False
                return left
            with self._lock:
                # The head can only have gone by the MAX_QUEUE trim in add().
                if self._queue and self._queue[0] is head:
                    self._queue.pop(0)
                    self._save()
            if verdict == "drop":
                _mac_log.debug("Mac 拒收这条报警（%s），丢掉不再补：%s", why, head.get("title", ""))
                _mac_log.warning("Mac 拒收这条报警，丢掉不再补")
            else:
                sent += 1
        if not self._ok:
            _mac_log.info("报警直送 Mac 又通了，这次送到 %d 条", sent)
        self._ok = True
        return 0

    def flush(self) -> "int | None":
        """Send what is queued. -> rows left, or None when another flush is already running
        (that one goes round again and takes what was added)."""
        if not self.enabled:
            return None
        with self._lock:
            if self._busy:
                self._again = True
                return None
            self._busy, self._again = True, False
        try:
            while True:
                left = self._drain()
                with self._lock:
                    if not self._again:
                        self._busy = False
                        return left
                    self._again = False
        except BaseException:
            with self._lock:
                self._busy = False
            raise

    def flush_async(self) -> "threading.Thread | None":
        """flush() on a thread of its own (never raises into the caller)."""
        if not self.enabled:
            return None

        def run() -> None:
            try:
                self.flush()
            except Exception:   # a bug here must not break anything else
                _mac_log.warning("报警直送 Mac 出错", exc_info=True)

        from ark_relay.features import errwatch  # noqa: PLC0415
        name = f"{errwatch.PUSH_THREAD}-mac" if errwatch.in_push_path() else "alarm-mac"
        t = threading.Thread(target=run, name=name, daemon=True)
        t.start()
        return t

    def push(self, row: dict) -> "threading.Thread | None":
        """Queue the row, then send the queue on a thread. -> that thread or None."""
        self.add(row)
        return self.flush_async()


# One MacPush per queue file, shared by the alarm path (notify.py) and the phone push (phone.py), so two
# drains never run on the same queue at once.
_SHARED: "dict[tuple[str, str], MacPush]" = {}
_SHARED_LOCK = threading.Lock()


def for_config(cfg) -> MacPush:
    key = (str(cfg.state_dir), str(getattr(cfg, "alert_push_url", "") or ""))
    with _SHARED_LOCK:
        return _SHARED.get(key) or _SHARED.setdefault(key, MacPush(cfg.state_dir, key[1]))


def flush_after_network_ok(cfg) -> "threading.Thread | None":
    """Something else just reached the internet (a phone state push went out): send what is still
    queued for the Mac now instead of waiting for the next alarm. 2026-11-13 08:22 an alarm queued as
    Windows went down was retried at 08:45 boot before Tailscale was up (timed out) and then sat on
    the machine until the next alarm. Rides on pushes the relay makes anyway - no timer of its own."""
    mp = for_config(cfg)
    return mp.flush_async() if mp.enabled and mp.pending() else None
