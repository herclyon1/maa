"""Endfield official bulletins: is today a version-update day?

Reads the game-hub aggregate endpoint for a 「版本更新说明」 post whose startAt
(the time service resumed) is today. Used by gameupdate.boot_check and as one
supporting line in the "cannot get into the game" verdict. Without `strict`, any
failure returns "".
"""
from __future__ import annotations

import json
import re
import urllib.request
import contextvars
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time
import urllib.error
from urllib.parse import urlsplit as _urlsplit
from datetime import datetime
from ark_relay.core import notify as netretry
from ark_relay.core.config import SERVER_TZ
from ark_relay.features import selfcheck as tape
from ark_relay.features.needtable import ForbiddenOverseasError, open_domestic_url

_URL = ("https://game-hub.hypergryph.com/bulletin/v2/aggregate"
        "?lang=zh-cn&platform=Windows&channel=1&type=0"
        "&code=endfield_5SD9TN&hideDetail=1")
_EF_UA = "curl/8.7.1"


def _items(node, out: list) -> None:
    if isinstance(node, dict):
        if "title" in node:
            out.append(node)
        for v in node.values():
            _items(v, out)
    elif isinstance(node, list):
        for v in node:
            _items(v, out)


def update_hint(now: datetime | None = None, fetch=None, strict: bool = False) -> str:
    """Returns e.g. 「官方公告：今天 10:00「雪凇幽梦」版本更新」, or an empty string.

    fetch can be injected. strict=True re-raises a read/parse failure instead of
    returning "" - the boot check needs to tell "unreadable" from "no update today".
    """
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    raw = None
    try:
        if fetch is None:
            req = urllib.request.Request(_URL, headers={"User-Agent": _EF_UA})
            got: dict = {}
            tried_ips: set[str] = set()
            pin = [""]

            def once(left):
                peer_ip = ""
                try:
                    with open_domestic_url(
                        req, timeout=left, pin_ip=pin[0], opener=urllib.request.urlopen,
                    ) as r:
                        peer_ip = netretry.response_peer_ip(r)
                        got["resp"] = r
                        return r.read()
                except Exception as exc:
                    if netretry.transient(exc):
                        alt = netretry.next_cdn_ip(req.full_url, tried_ips, peer_ip, pin[0],
                                                   opener=urllib.request.urlopen)
                        pin[0] = alt
                        if alt:
                            log.info("终末地官方公告读取失败（%s: %s），下次重试换地址 %s",
                                     type(exc).__name__, exc, alt)
                    raise
            # The 8 s this read always had, now shared by its tries (netretry.call).
            raw = netretry.call(once, "读终末地官方公告", 8, detail=_URL)
            tape.answer("web", _URL, body=raw, resp=got.get("resp"))     # the day's tape (selfcheck/tape.py)
            data = json.loads(raw.decode("utf-8"))
        else:
            data = fetch()
        items: list = []
        _items((data or {}).get("data") or {}, items)
        for it in items:
            head = str(it.get("header") or it.get("title") or "")
            if "版本更新说明" not in head:
                continue
            raw_ts = it.get("startAt")
            try:
                ts_val = int(raw_ts)
            except (TypeError, ValueError):
                ts_val = 0
            if ts_val <= 0:
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.debug("终末地版本更新公告「%s」缺少有效 startAt（%r），跳过", head, raw_ts)
                log.warning("终末地版本更新公告「%s」缺少有效 startAt，已跳过", head, extra=errwatch.no_hold())
                continue
            at = datetime.fromtimestamp(ts_val, tz=SERVER_TZ)
            if at.date() != now.date():
                continue
            m = re.search(r"「([^」]+)」", head)
            name = f"「{m.group(1)}」" if m else ""
            return f"官方公告：今天 {at:%H:%M} {name}版本更新"
    except Exception as exc:  # re-raised when strict
        if fetch is None and raw is None:
            tape.answer("web", _URL, error=exc)
        if strict:
            raise
        log.debug("终末地官方公告更新提示读取失败（%s: %s）", type(exc).__name__, exc)
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("终末地官方公告更新提示读取失败", exc_info=True, extra=errwatch.no_hold())
        return ""
    return ""


log = logging.getLogger("ark.maintenance")
_UA = "Mozilla/5.0"

Window = tuple[datetime, datetime, str]


# 无应答（超时/重置/DNS）间隔 GET_PAUSE 秒重试一次；HTTP 状态码错误不重试。
# 瞬态重试成功仅记 INFO（既不刷群也绝不进日报）；重试耗尽后抛出，由 today() 记 WARNING 直推企微群。
GET_ATTEMPTS = 2
GET_PAUSE = 3.0
GET_TIMEOUT = 20
TODAY_BUDGET = 60
_sleep = time.sleep
# When the running today() call's budget ends (time.monotonic()); None outside one.
_UNTIL: "contextvars.ContextVar[float | None]" = contextvars.ContextVar("maintenance_until", default=None)
# Per-today() host -> healthy failover edge IP cache (shared across concurrent games in the same call).
_RUN_PIN_IPS: "contextvars.ContextVar[dict[str, str] | None]" = contextvars.ContextVar("maintenance_pin_ips", default=None)
_PIN_LOCK = threading.Lock()


def _limit(timeout: float) -> float:
    """The time one try may take: `timeout`, or less when today()'s budget ends sooner."""
    until = _UNTIL.get()
    if until is None:
        return timeout
    left = until - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return min(timeout, left)


def _read_whole(req, end: float, limit: float, *,
                pin_ip: str = "", peer_box: "list[str] | None" = None,
                resp_box: "list | None" = None) -> str:
    """One request, read to the end unless time.monotonic() passes `end` first."""
    with open_domestic_url(req, timeout=limit, pin_ip=pin_ip, opener=urllib.request.urlopen) as r:
        if resp_box is not None:
            resp_box.append(r)
        req.status = getattr(r, "status", None)     # for the day's tape (_get)
        if peer_box is not None:
            peer_box[0] = netretry.response_peer_ip(r)
        read1 = getattr(r, "read1", None)
        if read1 is None:                      # a plain file-like answer
            return r.read().decode("utf-8", "replace")
        # Each socket read waits at most the time left (supports both httpx wrapper and CPython urllib).
        sock = getattr(r, "_sock", None)
        if sock is None:
            sock = getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)
        parts: list[bytes] = []
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError("timed out")
            if sock is not None and not r.isclosed():     # closed: read1 says b"" next
                sock.settimeout(left)
            chunk = read1(65536)
            if not chunk:
                body = b"".join(parts)
                rem = getattr(r, "length", None)
                if rem and not getattr(r, "chunked", False):
                    raise netretry.http.client.IncompleteRead(body, rem)
                return body.decode("utf-8", "replace")
            parts.append(chunk)


def _try(req, limit: float, *, pin_ip: str = "", peer_box: "list[str] | None" = None) -> str:
    """_read_whole within `limit` seconds. In a thread of its own so a stalled DNS
    or header dribble cannot exceed `limit`; if timed out after a response object
    was opened, actively close it to unblock the worker instead of leaking sockets."""
    end = time.monotonic() + limit
    box: dict = {}
    resp_box: list = []

    def run():
        try:
            box["page"] = _read_whole(req, end, limit, pin_ip=pin_ip, peer_box=peer_box, resp_box=resp_box)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller as is
            box["exc"] = exc

    worker = threading.Thread(target=run, daemon=True, name="maintenance-get")
    worker.start()
    worker.join(limit)
    if worker.is_alive():
        for r in list(resp_box):
            try:
                r.close()
            except Exception:  # noqa: BLE001
                pass
        worker.join(0.1)
        raise TimeoutError("timed out")
    if "exc" in box:
        raise box["exc"]
    return box["page"]


def _get(url: str, timeout: "float | None" = None) -> str:
    timeout = timeout or GET_TIMEOUT
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    host = (_urlsplit(url).hostname or "").lower().rstrip(".")
    pin_map = _RUN_PIN_IPS.get()
    cached_pin = ""
    if pin_map is not None and host and netretry.is_real_urlopen(urllib.request.urlopen):
        with _PIN_LOCK:
            cached_pin = pin_map.get(host, "")
    first, tried_ips, pin_ip, i = "", set(), cached_pin, 0
    while True:
        peer_box = [""]
        try:
            page = _try(req, _limit(timeout), pin_ip=pin_ip, peer_box=peer_box)
        except ForbiddenOverseasError as exc:
            tape.answer("web", url, error=exc)
            raise
        except Exception as exc:  # timeout, reset, DNS, or transient gateway 502/503/504
            if pin_map is not None and host and pin_ip:
                with _PIN_LOCK:
                    if pin_map.get(host) == pin_ip:
                        pin_map.pop(host, None)
            is_http = isinstance(exc, urllib.error.HTTPError)
            # The site's answer is not tried again; a gateway's 502 / 503 / 504 is the
            # network in front of it and is (netretry.transient; dispatch relay-opt-round3-1108 O-03).
            transient = netretry.transient(exc) if is_http else True
            alt = netretry.next_cdn_ip(url, tried_ips, peer_box[0], pin_ip, opener=urllib.request.urlopen) if transient else ""
            cap = max(GET_ATTEMPTS, 3) if (GET_ATTEMPTS >= 2 and alt) else GET_ATTEMPTS
            until = _UNTIL.get()
            if not transient or i + 1 >= cap or (until is not None and until - time.monotonic() <= GET_PAUSE):
                tape.answer("web", url, error=exc)        # the day's tape (selfcheck/tape.py)
                raise
            first = first or (f"回了 {exc.code}" if is_http else f"{type(exc).__name__}: {exc}")
            pin_ip = alt
            note = f"（换地址 {alt}）" if alt else ""
            if is_http:
                log.info("维护公告：%s 回了 %d，%.0f 秒后再试一次%s", url, exc.code, GET_PAUSE, note)
            else:
                log.info("维护公告：%s 没响应（%s），%.0f 秒后再试一次%s", url, exc, GET_PAUSE, note)
            _sleep(GET_PAUSE)
            i += 1
            continue
        if pin_map is not None and host and pin_ip and i > 0:
            with _PIN_LOCK:
                pin_map[host] = pin_ip
        if i:
            # 维护公告官网瞬态重试成功：记 info（绝不进日报）；全部重试失败时向上抛异常并由 today() 直推企微群。
            log.info("停服维护公告的官网第一次没响应，%.0f 秒后再取一次，取到了\n%s 第一次：%s",
                     GET_PAUSE * i, url, first)
        tape.answer("web", url, body=page, resp=req)
        return page


def _text(page: str) -> str:
    """用 selectolax (Lexbor HTML5) 提取维护公告页面纯文本，替代脆弱正则去标签。"""
    from selectolax.lexbor import LexborHTMLParser  # noqa: PLC0415

    return re.sub(r"\s+", " ", LexborHTMLParser(page or "").text(separator=" "))


# ── Arknights ──
# Pages of the ANNOUNCEMENT tab to search (6 posts a page).
_AK_PAGES = 2
_AK_TITLE = re.compile(r"(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2}).*?(停机维护|停机更新|维护公告)")
_AK_BODY = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})\s*[-~～至]\s*(?:(\d{4})年(\d{1,2})月(\d{1,2})日\s*)?(\d{1,2}):(\d{2})")


def arknights_window(now: datetime | None = None, get=_get) -> Window | None:
    from ark_relay.features.banners import ak_news_pages, ak_post_text  # noqa: PLC0415
    for items in ak_news_pages(get, "ANNOUNCEMENT", _AK_PAGES):
        for cid, title, _posted in items:
            if not _AK_TITLE.search(title) or not (m := _AK_BODY.search(ak_post_text(get, cid))):
                continue
            y, mo, d, h1, m1, y2, mo2, d2, h2, m2 = m.groups()
            start = datetime(int(y), int(mo), int(d), int(h1), int(m1), tzinfo=SERVER_TZ)
            end = datetime(int(y2 or y), int(mo2 or mo), int(d2 or d), int(h2), int(m2), tzinfo=SERVER_TZ)
            return start, end, f"官方公告：{title}（{start:%m-%d %H:%M}–{end:%H:%M}）"
    return None


# ── Endfield ──
# One page of the backend list: the newest 20 posts.
_EF_BODY = re.compile(r"维护时间\s*(\d{4})/(\d{1,2})/(\d{1,2})\s*(\d{1,2}):(\d{2})\s*[-~～]\s*(\d{4})/(\d{1,2})/(\d{1,2})\s*(\d{1,2}):(\d{2})")


def endfield_window(now: datetime | None = None, get=_get) -> Window | None:
    from ark_relay.features.banners import _EF_CMS_LIST, _EF_CMS_POST, _ef_cms_text  # noqa: PLC0415
    d = json.loads(get(_EF_CMS_LIST.format(page=1)))
    if d.get("code") != 0:
        raise ValueError(f"终末地官网列表返回 code={d.get('code')!r}")
    # Sorted newest first by displayTime; the backend's own order is not by date.
    for it in sorted((d.get("data") or {}).get("list") or [], key=lambda it: -int(it.get("displayTime") or 0)):
        cid, title = str(it.get("cid") or ""), str(it.get("title") or "")
        if "预告" not in title and "维护" not in title:
            continue
        post = json.loads(get(_EF_CMS_POST.format(cid=cid)))
        if not (m := _EF_BODY.search(_ef_cms_text(str((post.get("data") or {}).get("data") or "")))):
            continue
        g = [int(x) for x in m.groups()]
        start, end = datetime(*g[:5], tzinfo=SERVER_TZ), datetime(*g[5:], tzinfo=SERVER_TZ)
        return start, end, f"官方公告：{title}（{start:%m-%d %H:%M}–{end:%H:%M}）"
    return None


# ── Wuthering Waves ──
_WW_NOTICE = ("https://aki-gm-resources-back.aki-game.com/gamenotice/G152/"
              "76402e5b20be2c39f095a152090afddc/zh-Hans.json")
_WW_BODY = re.compile(r"更新维护时间[：:]\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})\s*[~～-]\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})")


def wuwa_window(now: datetime | None = None, get=_get) -> Window | None:
    """The official site's 「X.Y版本更新维护预告」 (a week ahead) when its window
    ends today or later; otherwise the in-game bulletin's newest 「版本内容说明」 -
    the path for a version the site posted no 预告 for, and after the window.
    """
    from ark_relay.features.banners import _WW_SITE_ARTICLES, newest_version, wuwa_maint_notice  # noqa: PLC0415
    local = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ).replace(tzinfo=None)
    site = wuwa_maint_notice(json.loads(get(_WW_SITE_ARTICLES)), local, get=get)
    if site and site[2].date() >= local.date():
        ver, a, b = site
        start, end = a.replace(tzinfo=SERVER_TZ), b.replace(tzinfo=SERVER_TZ)
        return start, end, f"官方公告：《鸣潮》{ver}版本更新维护预告（{start:%m-%d %H:%M}–{end:%H:%M}）"
    data = json.loads(get(_WW_NOTICE))
    items = [(str(n.get("tabTitle") or ""), str(n.get("content") or ""))
             for n in (data.get("game") or []) if "版本内容说明" in str(n.get("tabTitle") or "")]
    body = _text(newest_version(items))
    if not (m := _WW_BODY.search(body)):
        return None
    g = [int(x) for x in m.groups()]
    start, end = datetime(*g[:5], tzinfo=SERVER_TZ), datetime(*g[5:], tzinfo=SERVER_TZ)
    title = next((t for t, c in items if _text(c) == body), "版本更新")
    return start, end, f"官方公告：{title.strip().splitlines()[-1]}（{start:%m-%d %H:%M}–{end:%H:%M}）"


SCRIPT_OF = {"明日方舟": "MAA", "终末地": "MaaEnd", "鸣潮": "OK-WW"}
SOURCES = {"明日方舟": arknights_window, "终末地": endfield_window, "鸣潮": wuwa_window}


# The bulletins are read through a cache: every phone state push builds tomorrow's
# plan (phone.state_payload -> plan.next_plan -> maintenance_lines -> today). A
# successful read is reused for OK_TTL seconds; a failed one is not retried for
# FAIL_TTL seconds, and that repeat is logged at INFO, not as a new fault.
OK_TTL = 3600
FAIL_TTL = 300
_CACHE: "dict[tuple[str, object], tuple[float, object]]" = {}  # (game, day asked) -> (when, window or None or exception)
_CACHE_LOCK = threading.Lock()
_SITE = {"明日方舟": "ak.hypergryph.com / web-news.hypergryph.com", "终末地": "web-news.hypergryph.com",
         "鸣潮": "鸣潮官网 kurogame.com / aki-game.com 的游戏内公告"}


# Per game, the real reads this process made (not cache hits): count, failures,
# last time.
_STATS: "dict[str, dict]" = {}


def stats() -> "dict[str, dict]":
    """{game: {"fetch": n, "fail": n, "last": unix time, "last_ok": bool, "why": str}}
    of the real reads this process made (served from the cache not counted)."""
    with _CACHE_LOCK:
        return {g: dict(v) for g, v in _STATS.items()}


class _Cached(Exception):
    """A failure served from the cache: the real read failed less than
    FAIL_TTL ago and was reported then."""


def _read(game: str, fn, now: datetime):
    """fn(now) through the cache. Raises what fn raised, or _Cached while that
    failure is younger than FAIL_TTL. Keyed by the server day `now` falls on: the
    plan asks about tomorrow and the boot check about today, and 鸣潮's answer
    depends on the day (s16 #3)."""
    t, key = time.time(), (game, now.astimezone(SERVER_TZ).date())
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit is not None:
        at, got = hit
        if isinstance(got, Exception):
            if t - at < FAIL_TTL:
                raise _Cached(str(got)) from got
        elif t - at < OK_TTL:
            return got
    _missing = object()
    got = _missing
    err_why: str | None = None
    try:
        got = fn(now)
    except Exception as exc:
        got, err_why = exc, f"{type(exc).__name__}: {exc}"[:200]
        raise
    finally:
        if got is not _missing:
            with _CACHE_LOCK:
                _CACHE[key] = (t, got)
                row = _STATS.setdefault(game, {"fetch": 0, "fail": 0, "last": 0.0, "last_ok": True, "why": ""})
                row["fetch"], row["last"], row["last_ok"] = row["fetch"] + 1, t, err_why is None
                if err_why is not None:
                    row["fail"], row["why"] = row["fail"] + 1, err_why
    return got


def today(now: datetime | None = None, sources=None,
          failed: list[str] | None = None) -> dict[str, Window]:
    """Games with downtime maintenance today -> their window.

    A list and a post per game (the three official sources through the cache
    above; `sources` given = read as given, uncached). A game whose bulletin
    could not be fetched is left out of the result and, when `failed` is given,
    appended to it - so the caller can tell "read it, no maintenance" from
    "could not read it" (an empty dict alone says both).

    A read that fails is a WARNING (the site or the network is down, not this
    code - and the caller may not know today's window); the same failure
    served from the cache within FAIL_TTL is INFO.
    """
    now = now or datetime.now(tz=SERVER_TZ)
    out: dict[str, Window] = {}
    items = list((sources if sources is not None else SOURCES).items())
    deadline = time.monotonic() + TODAY_BUDGET
    pin_map: dict[str, str] = {}
    use_uncached = sources is not None

    def _fetch_one(game: str, fn):
        t_budget = _UNTIL.set(deadline)
        t_pin = _RUN_PIN_IPS.set(pin_map)
        try:
            w = fn(now) if use_uncached else _read(game, fn, now)
            return ("ok", w, None)
        except _Cached:
            return ("cached", None, None)
        except Exception as exc:  # noqa: BLE001
            return ("err", None, exc)
        finally:
            _RUN_PIN_IPS.reset(t_pin)
            _UNTIL.reset(t_budget)

    # 三家官网彼此独立，并发拉取：单家 CDN 抖动不再耗光串行 TODAY_BUDGET 把排在后面的鸣潮饿死（#259 根治）。
    if len(items) > 1:
        with ThreadPoolExecutor(max_workers=len(items), thread_name_prefix="maint") as pool:
            futs = [(game, pool.submit(_fetch_one, game, fn)) for game, fn in items]
            results = [(game, fut.result()) for game, fut in futs]
    else:
        results = [(game, _fetch_one(game, fn)) for game, fn in items]

    for game, (status, w, exc) in results:
        if status == "cached":
            log.info("维护公告：%s 官方公告刚才取不到，%d 分钟内不再去取", game, FAIL_TTL // 60)
            if failed is not None:
                failed.append(game)
            continue
        if status == "err":
            log.warning("维护公告：%s 官方公告取不到（%s%s），这次不知道它有没有停服维护",
                        game, _SITE.get(game, "官网"), f"：{exc}" if str(exc) else "",
                        exc_info=(type(exc), exc, exc.__traceback__))
            if failed is not None:
                failed.append(game)
            continue
        if w and w[0].date() <= now.date() <= w[1].date():
            out[game] = w
    return out
