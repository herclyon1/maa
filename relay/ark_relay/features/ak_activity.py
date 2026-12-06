"""R-14: Detect newly opened or rerun Arknights activities and notify once.

Combines two authoritative sources:
1. Official Arknights news API (`https://ak.hypergryph.com/api/news?category=ACTIVITY`,
   plus bulletin detail `https://web-news.hypergryph.com/api/bulletin/{cid}`), keeping
   reruns (复刻) and recognizing SideStory / 故事集 / 主题活动 / 限时活动 while
   filtering out gacha-only notices and non-gameplay community contests.
2. Local MAA stage activity file (`<maa_dir>/cache/gui/StageActivityV2.json`,
   `Official.sideStoryStage`), checking `UtcStartTime` and `UtcExpireTime` against
   the server clock.

Deduplication is persisted in `state.json` (`marks["ak_activity:<id>"]`), storing
every alias (MAA stage key, official `cid=<id>`, and normalized name + start date)
so both sources merge cleanly without duplicate pushes while never suppressing a
future rerun that reuses a generic slot key like `SSReopen`.
"""
from __future__ import annotations

import html
import http.client
import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ark_relay.core import config, plan, texts
from ark_relay.core.config import SERVER_TZ

log = logging.getLogger("ark.ak_activity")

AK_NEWS_API = "https://ak.hypergryph.com/api/news?category=ACTIVITY&page={page}"
AK_POST_API = "https://web-news.hypergryph.com/api/bulletin/{cid}?lang=zh-cn&code=arknights"
_UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

NEWS_CHECK_INTERVAL_S = 1800.0
NEWS_MAX_PAGES = 2
# 官网拉取失败（重试也没成）后，隔多久再试一次：不用等满 30 分钟，也不会每一跳都去拉。
NEWS_RETRY_AFTER_FAIL_S = 300.0
# 单个网址的重试：一共试几次、每次失败后等几秒（只对网络抖动、超时、5xx 重试，4xx 不重试）。
NEWS_HTTP_ATTEMPTS = 3
NEWS_HTTP_BACKOFF_S = (1.0, 3.0)
# 上次去官网拉列表的时刻（unix 秒）存在 state.json 的这一条 marks 里，中继重启后接着节流，
# 不会每重启一次就去官网拉一遍（D-49）。键名带 @，任何活动的标识都不会长这样。
NEWS_POLL_MARK = "ak_activity:@news_poll"
# 存下的时刻比现在还晚超过这么多秒，说明那时或现在的时钟拨错了：这条记录作废，照常去拉，
# 不让一条将来时刻的记录把官网检查永远挡住。
NEWS_POLL_FUTURE_SLACK_S = 120.0
# 官网 displayTime 偶尔是毫秒；大于这个数就按毫秒读（秒数要到 5138 年才会这么大）。
_MS_EPOCH_THRESHOLD = 1e11
DEFAULT_ACTIVITY_SPAN_DAYS = 14

_REUSABLE_STAGE_KEYS = frozenset({"ssreopen", "reopen", "rerun", "sidestoryreopen"})
_EXCLUDE_TITLE_HINTS = (
    "创作征集", "征集活动", "周边", "音乐会", "音律联觉",
    "漫展", "线下", "前瞻特别节目", "特别节目", "直播", "问卷", "壁纸", "表情包",
)
_ACTIVITY_TITLE_HINTS = (
    "[活动预告]", "sidestory", "故事集", "限时活动", "主题活动", "主题曲",
    "危机合约", "生息演算", "集成战略", "保全派驻", "矢量突破",
    "引航者试炼", "联锁竞赛", "多维合作", "感谢庆典", "嘉年华", "特别活动",
)

_QUOTE_NAME = re.compile(r"「([^」]+)」")
_SECTION_ONE = re.compile(r"(?:^|\n)一、([^\n]*)")
_SECTION_TWO = re.compile(r"\n二、")
_STAGE_TIME_ANCHOR = re.compile(r"活动关卡[^\n]{0,24}(?:开启|开放)时间")
_TIME_SPAN = re.compile(
    r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*(?:(上午|下午)?(\d{1,2}):(\d{2})|(版本更新后))\s*[-~～]\s*"
    r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*(上午|下午)?(\d{1,2}):(\d{2})"
)
_STAGE_CODE = re.compile(r"^[A-Z]{2,4}-\d{1,2}$")
_NORM_STRIP = re.compile(r"[\s·•\-_—:：!！?？,，.。'\"「」【】\[\]()（）]")

_last_news_poll: dict[str, float] = {}
_last_cache_err: dict[str, str] = {}


@dataclass(frozen=True)
class AkActivity:
    """One Arknights in-game activity detected from local MAA data or official news."""

    activity_id: str
    name: str
    kind: str
    rerun: bool
    start: datetime
    end: datetime | None
    source: str
    aliases: tuple[str, ...] = ()
    stages: tuple[str, ...] = ()

    def all_ids(self) -> tuple[str, ...]:
        items: list[str] = [self.activity_id, *self.aliases, canonical_alias(self.name, self.start)]
        return tuple(dict.fromkeys(x for x in items if x))


def _norm_name(name: str) -> str:
    cleaned = str(name or "").replace("复刻", "").strip()
    return _NORM_STRIP.sub("", cleaned).lower()


def canonical_alias(name: str, start: datetime) -> str:
    """Stable cross-source dedupe alias built from normalized event name and Beijing opening date."""
    norm = _norm_name(name)
    day = start.astimezone(SERVER_TZ).strftime("%Y-%m-%d")
    return f"name:{norm}@{day}" if norm else f"day:{day}"


def _try_strptime(text: str, fmt: str, tz: timezone) -> datetime | None:
    try:
        return datetime.strptime(text, fmt).replace(tzinfo=tz).astimezone(SERVER_TZ)
    except ValueError:
        return None


def _parse_tz_hours(raw: Any, default: int = 8) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _parse_maa_time(raw: str, tz_hours: int) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    tz = timezone(timedelta(hours=tz_hours))
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M"):
        if dt := _try_strptime(text, fmt, tz):
            return dt
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(SERVER_TZ)


def _extract_stages(node: dict[str, Any]) -> tuple[str, ...]:
    raw = node.get("Stages")
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        val = str(item.get("Value") or item.get("Display") or "").strip()
        if _STAGE_CODE.match(val) and val not in out:
            out.append(val)
    return tuple(out)


def _side_story_entries(side_story: dict[str, Any]):
    """Each `Official.sideStoryStage` entry that has an `Activity` block, as
    (key, node, start, end, tip, name): start / end on the server clock (None when
    unparsable), the name from StageName, else the first 「…」 in the tip, else the key."""
    for raw_key, node in side_story.items():
        if not isinstance(node, dict):
            continue
        act = node.get("Activity")
        if not isinstance(act, dict):
            continue
        tz_hours = _parse_tz_hours(act.get("TimeZone", 8))
        start = _parse_maa_time(str(act.get("UtcStartTime") or ""), tz_hours)
        end = _parse_maa_time(str(act.get("UtcExpireTime") or ""), tz_hours)
        key = str(raw_key or "").strip()
        tip = str(act.get("Tip") or "").strip()
        name = str(act.get("StageName") or "").strip()
        if not name and (m := _QUOTE_NAME.search(tip)):
            name = m.group(1).strip()
        yield key, node, start, end, tip, name or key or "当期活动"


def _activity_file(automas_dir: Path | None, maa_dir: Path | None, cache_path: Path | None) -> Path | None:
    """`cache_path`, else MAA's `cache/gui/StageActivityV2.json` (MAA's folder from `maa_dir`
    or AUTO-MAS's MAA script); None when MAA's folder is unknown."""
    if cache_path is not None:
        return cache_path
    base = maa_dir or plan.script_dir(automas_dir, "MAA")
    return Path(base) / "cache" / "gui" / "StageActivityV2.json" if base else None


def parse_stage_activity_v2(data: dict[str, Any]) -> list[AkActivity]:
    """Parse MAA `StageActivityV2.json` `Official.sideStoryStage` entries."""
    official = data.get("Official") if isinstance(data, dict) else None
    side_story = official.get("sideStoryStage") if isinstance(official, dict) else None
    if not isinstance(side_story, dict):
        return []
    out: list[AkActivity] = []
    for key, node, start, end, tip, name in _side_story_entries(side_story):
        if start is None:
            continue
        rerun = ("复刻" in tip) or ("复刻" in name) or (key.lower() in _REUSABLE_STAGE_KEYS)
        if "故事集" in tip:
            kind = "故事集"
        elif "主题" in tip:
            kind = "主题活动"
        else:
            kind = "支线活动"
        if not key or key.lower() in _REUSABLE_STAGE_KEYS:
            act_id = f"{key or 'stage'}:{start:%Y%m%d}"
            aliases = (act_id, canonical_alias(name, start))
        else:
            act_id = key
            aliases = (key, canonical_alias(name, start))
        out.append(AkActivity(
            activity_id=act_id,
            name=name,
            kind=kind,
            rerun=rerun,
            start=start,
            end=end,
            source="MAA活动表",
            aliases=aliases,
            stages=_extract_stages(node),
        ))
    return out


def read_local_activities(automas_dir: Path | None, *, maa_dir: Path | None = None,
                          cache_path: Path | None = None) -> list[AkActivity]:
    """Read activities from local `StageActivityV2.json`. Returns [] when absent/unreadable."""
    path = _activity_file(automas_dir, maa_dir, cache_path)
    if path is None:
        return []
    key = str(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _last_cache_err.pop(key, None)
        return []
    except (OSError, ValueError) as exc:
        err_key = f"{type(exc).__name__}: {exc}"
        if _last_cache_err.get(key) != err_key:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("MAA 活动表读不了（%s）：%s", path, exc, extra=errwatch.no_hold())
            _last_cache_err[key] = err_key
        return []
    _last_cache_err.pop(key, None)
    return parse_stage_activity_v2(raw)


def _strip_html(raw: str) -> str:
    txt = re.sub(r"<(?:br|/p|/div|/li|/h\d)[^>]*>", "\n", str(raw or ""), flags=re.I)
    txt = html.unescape(re.sub(r"<[^>]+>", "", txt))
    return "\n".join(line.strip() for line in txt.splitlines() if line.strip())


def is_activity_news_title(title: str) -> bool:
    """True for in-game Arknights activity opening/rerun announcements (not gacha-only/fanart)."""
    t = str(title or "").strip()
    if not t:
        return False
    if "开启" not in t and "开放" not in t:
        return False
    if any(bad in t for bad in _EXCLUDE_TITLE_HINTS):
        return False
    low = t.lower()
    has_hint = any(h in low for h in _ACTIVITY_TITLE_HINTS)
    # Standalone gacha notices (e.g. 「限时寻访即将开启」) belong to banners.py, not R-14.
    if "寻访" in t and not has_hint:
        return False
    if has_hint:
        return True
    return "复刻" in t and ("活动" in t or "关卡" in t)


def _infer_year(month: int, posted: datetime) -> int:
    # A post gives no year (most of them); a banner opens within weeks of its
    # post, so a month far behind the posting month is the next year's
    # (posted 12-22, opens 01-01).
    return posted.year + (1 if month < posted.month - 6 else 0)


def _span_parts(m: re.Match[str], posted: datetime) -> tuple[datetime, datetime, str]:
    """(start, end, note) of one `_TIME_SPAN` match, naive on the server clock (also
    arknights._ak_span): the year from the post when it gives none, 下午 adds 12 hours,
    an end month before the start month is the next year. `note` is 「版本更新后」 when
    that is all the post says of the opening clock (start 00:00 then), else ""."""
    y1, mo, d, ap1, hh, mm, note, y2, mo2, d2, ap2, hh2, mm2 = m.groups()
    mo, d, mo2, d2 = int(mo), int(d), int(mo2), int(d2)
    year = int(y1) if y1 else _infer_year(mo, posted)
    if note:
        start = datetime(year, mo, d)
    else:
        start = datetime(year, mo, d, int(hh) + (12 if ap1 == "下午" and int(hh) < 12 else 0), int(mm))
    year2 = int(y2) if y2 else year + (1 if mo2 < mo else 0)
    end = datetime(year2, mo2, d2, int(hh2) + (12 if ap2 == "下午" and int(hh2) < 12 else 0), int(mm2))
    return start, end, note or ""


def _section_one(body: str) -> str:
    m1 = _SECTION_ONE.search(body)
    sub = body[m1.start():] if m1 else body
    m2 = _SECTION_TWO.search(sub)
    return sub[:m2.start()] if m2 else sub


def _classify_kind(title: str, sec1: str) -> str:
    combined = f"{title}\n{sec1}"
    if "sidestory" in combined.lower():
        return "支线活动"
    if "故事集" in combined:
        return "故事集"
    if any(k in combined for k in ("主题活动", "主题曲", "感谢庆典", "嘉年华", "危机合约", "矢量突破", "引航者试炼")):
        return "主题活动"
    return "限时活动"


def _extract_news_name(title: str, sec1: str) -> str:
    # Prefer SideStory/故事集 quoted name in title first, then in section 1.
    if m := _QUOTE_NAME.search(title):
        return m.group(1).strip()
    if m := re.search(r"(?:SideStory|故事集)「([^」]+)」", sec1, flags=re.I):
        return m.group(1).strip()
    if m := _QUOTE_NAME.search(sec1.splitlines()[0] if sec1 else ""):
        return m.group(1).strip()
    cleaned = re.sub(r"^\[[^\]]+\]", "", title).strip()
    cleaned = re.sub(r"(?:限时)?(?:复刻)?(?:即将)?(?:开启|开放)$", "", cleaned).strip()
    return cleaned or title.strip()


def parse_activity_bulletin(cid: str, title: str, body_html_or_text: str,
                            posted: datetime) -> AkActivity | None:
    """Parse one official Arknights activity bulletin into an AkActivity, or None."""
    if not is_activity_news_title(title):
        return None
    posted_bj = posted.astimezone(SERVER_TZ) if posted.tzinfo else posted.replace(tzinfo=SERVER_TZ)
    text = _strip_html(body_html_or_text)
    sec1 = _section_one(text)
    # Prefer the activity stage window (e.g. 11-22 04:00 ~ 12-02 03:59) when published.
    span_match = None
    if anchor := _STAGE_TIME_ANCHOR.search(sec1):
        span_match = _TIME_SPAN.search(sec1[anchor.start():])
    if span_match is None:
        span_match = _TIME_SPAN.search(sec1) or _TIME_SPAN.search(text)
    if span_match is None:
        return None
    start, end, _note = _span_parts(span_match, posted_bj)
    start, end = start.replace(tzinfo=SERVER_TZ), end.replace(tzinfo=SERVER_TZ)
    name = _extract_news_name(title, sec1)
    first_line = sec1.splitlines()[0] if sec1 else ""
    rerun = ("复刻" in title) or ("复刻" in first_line)
    kind = _classify_kind(title, sec1)
    cid_s = str(cid or "").strip()
    act_id = f"cid={cid_s}" if cid_s else f"news:{start:%Y%m%d}"
    aliases = tuple(dict.fromkeys(x for x in (
        act_id,
        f"cid:{cid_s}" if cid_s else "",
        canonical_alias(name, start),
    ) if x))
    return AkActivity(
        activity_id=act_id,
        name=name,
        kind=kind,
        rerun=rerun,
        start=start,
        end=end,
        source="方舟官网公告",
        aliases=aliases,
    )


def _transient(exc: BaseException) -> bool:
    """值得重试的失败：网络抖动、超时、TLS 握手异常、连接断开、读到一半、服务器 5xx。

    4xx（地址不对、被拒）与海外域名拦截（ForbiddenOverseasError）重试也没用，
    直接放弃；解析错（不是网络问题）也不重试。"""
    from ark_relay.features.needtable import ForbiddenOverseasError  # noqa: PLC0415

    if isinstance(exc, ForbiddenOverseasError):
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError,
                            http.client.IncompleteRead, http.client.RemoteDisconnected))


def _http_text(url: str, timeout: float = 12.0, *, attempts: int = NEWS_HTTP_ATTEMPTS,
               sleep=time.sleep) -> str:
    """GET 一个方舟官网活动公告网址，统一经国内域名白名单与逐跳防跳转护栏，返回正文文字；
    网络类失败通过 tenacity 按 NEWS_HTTP_BACKOFF_S 退避重试，一共最多 attempts 次，
    绝不重试 4xx 与境外域名拦截，最后一次仍失败则原样抛出。"""
    from ark_relay.features.needtable import open_domestic_url  # noqa: PLC0415

    tries = max(1, int(attempts))

    def _once() -> str:
        req = urllib.request.Request(url, headers={"User-Agent": _UA_BROWSER})
        with open_domestic_url(req, timeout=timeout, opener=urllib.request.urlopen) as resp:
            return resp.read().decode("utf-8", errors="replace")

    try:
        from tenacity import Retrying, retry_if_exception, stop_after_attempt  # noqa: PLC0415
    except ImportError:
        Retrying = None  # type: ignore[assignment]
        retry_if_exception = stop_after_attempt = None  # type: ignore[assignment]
    if Retrying is None:
        for n in range(1, tries + 1):
            try:
                return _once()
            except Exception as exc:  # 是否重试由 _transient 判断，其余原样抛出
                if n >= tries or not _transient(exc):
                    raise
                wait = NEWS_HTTP_BACKOFF_S[min(n - 1, len(NEWS_HTTP_BACKOFF_S) - 1)]
                log.info("方舟官网 %s 第 %d 次没拉到（%s），%.0f 秒后再试", url, n, type(exc).__name__, wait)
                sleep(wait)
        raise AssertionError("unreachable")

    def _backoff(retry_state) -> float:
        idx = max(0, min(retry_state.attempt_number - 1, len(NEWS_HTTP_BACKOFF_S) - 1))
        return float(NEWS_HTTP_BACKOFF_S[idx])

    def _before_sleep(retry_state) -> None:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        wait = retry_state.next_action.sleep if retry_state.next_action else 0.0
        log.info("方舟官网 %s 第 %d 次没拉到（%s），%.0f 秒后再试",
                 url, retry_state.attempt_number, type(exc).__name__ if exc else "Error", wait)

    retrying = Retrying(
        stop=stop_after_attempt(tries),
        wait=_backoff,
        retry=retry_if_exception(_transient),
        before_sleep=_before_sleep,
        sleep=sleep,
        reraise=True,
    )
    return retrying(_once)


def _fetch_post_body(get, cid: str, post_text=None) -> str:
    if post_text is not None:
        return str(post_text(cid) or "")
    raw = json.loads(get(AK_POST_API.format(cid=cid)))
    if raw.get("code") != 0:
        raise ValueError(f"方舟官网详情 {cid} 返回异常 code={raw.get('code')!r}")
    return str((raw.get("data") or {}).get("data") or "")


def _parse_news_item(get, post_text, cid: str, title: str, posted: datetime) -> AkActivity | None:
    try:
        body = _fetch_post_body(get, cid, post_text=post_text)
        return parse_activity_bulletin(cid, title, body, posted)
    except Exception as exc:  # noqa: BLE001 - one bad bulletin must not hide others
        log.debug("读取方舟活动公告详情 %s 失败（%s: %s），跳过该条", cid, type(exc).__name__, exc)
        log.info("读取明日方舟活动公告详情失败，已跳过该条", exc_info=True)
        return None


def _posted_at(raw: Any) -> datetime:
    """公告的发布时刻（北京时间）。官网的 displayTime 是 unix 秒；是毫秒、是字符串、
    缺了、是负数或大到算不出日期时，都退回「现在」（它只用来推断「11月22日」是哪一年），
    不让一条怪数据把整页公告都丢掉。"""
    try:
        ts = float(raw)
    except (TypeError, ValueError):
        return datetime.now(tz=SERVER_TZ)
    if ts > _MS_EPOCH_THRESHOLD:
        ts /= 1000.0
    if not ts > 0:      # 0、负数、NaN 都算没有
        return datetime.now(tz=SERVER_TZ)
    try:
        return datetime.fromtimestamp(ts, tz=SERVER_TZ)
    except (OverflowError, OSError, ValueError):
        return datetime.now(tz=SERVER_TZ)


def _news_page(getter, page: int) -> tuple[list, bool]:
    """拉官网活动列表第 page 页，返回 (公告条目列表, 是不是最后一页)。

    返回的不是 JSON、不是对象、code 不是 0 都抛 ValueError（说清是第几页）；
    list 不是列表时当这一页是空的。"""
    try:
        d = json.loads(getter(AK_NEWS_API.format(page=page)))
    except ValueError as exc:
        raise ValueError(f"方舟官网活动列表第 {page} 页不是合法 JSON（{exc}）") from exc
    if not isinstance(d, dict):
        raise ValueError(f"方舟官网活动列表第 {page} 页返回的不是对象（{type(d).__name__}）")
    if d.get("code") != 0:
        raise ValueError(f"方舟官网活动列表第 {page} 页返回异常 code={d.get('code')!r}")
    data = d.get("data")
    data = data if isinstance(data, dict) else {}
    items = data.get("list")
    items = items if isinstance(items, list) else []
    return items, bool(data.get("end")) or not items


def fetch_official_activities(*, get=None, post_text=None, max_pages: int = NEWS_MAX_PAGES) -> list[AkActivity]:
    """Fetch recent Arknights activity announcements from `ak.hypergryph.com/api/news`.

    第 1 页拉不到就整体失败（抛错，调用方本轮只用本地活动表）；第 2 页往后拉不到时，
    已经拿到的前几页照样用，只记一行日志（D-49）。"""
    getter = get or _http_text
    out: list[AkActivity] = []
    seen_cids: set[str] = set()
    for page in range(1, max_pages + 1):
        try:
            items, last = _news_page(getter, page)
        except Exception as exc:  # 后面的页坏了不该连累已拿到的前几页（第 1 页照样抛出）
            if page == 1:
                raise
            log.info("方舟官网活动列表第 %d 页没拉到（%s），本轮先用前 %d 页", page, exc, page - 1)
            break
        for it in items:
            if not isinstance(it, dict):
                continue
            cid = str(it.get("cid") or "").strip()
            title = str(it.get("title") or "").strip()
            if not cid or cid in seen_cids or not is_activity_news_title(title):
                continue
            seen_cids.add(cid)
            posted = _posted_at(it.get("displayTime"))
            if act := _parse_news_item(getter, post_text, cid, title, posted):
                out.append(act)
        if last:
            break
    return out


def _same_activity(a: AkActivity, b: AkActivity) -> bool:
    if set(a.all_ids()) & set(b.all_ids()):
        return True
    na, nb = _norm_name(a.name), _norm_name(b.name)
    if not na or not nb or (na != nb and na not in nb and nb not in na):
        return False
    return abs((a.start.astimezone(SERVER_TZ).date() - b.start.astimezone(SERVER_TZ).date()).days) <= 1


def _merge_pair(base: AkActivity, extra: AkActivity) -> AkActivity:
    # Prefer specific non-cid MAA id when available, keeping every alias from both sources.
    primary = base.activity_id
    if primary.startswith("cid=") and not extra.activity_id.startswith("cid="):
        primary = extra.activity_id
    aliases = tuple(dict.fromkeys((*base.all_ids(), *extra.all_ids())))
    stages = base.stages or extra.stages
    end = base.end or extra.end
    # Prefer MAA's stage end over a later shop-only end when MAA cache is one of the sources.
    if extra.source == "MAA活动表" and extra.end is not None:
        end = extra.end
    sources = " + ".join(dict.fromkeys(s for s in (base.source, extra.source) if s))
    return AkActivity(
        activity_id=primary,
        name=base.name if len(base.name) >= len(extra.name) else extra.name,
        kind=base.kind if base.kind != "限时活动" else extra.kind,
        rerun=base.rerun or extra.rerun,
        start=min(base.start, extra.start),
        end=end,
        source=sources,
        aliases=aliases,
        stages=stages,
    )


def merge_activities(cache_acts: list[AkActivity], news_acts: list[AkActivity]) -> list[AkActivity]:
    """Merge local MAA cache entries and official news entries into deduplicated events."""
    merged: list[AkActivity] = []
    for act in [*cache_acts, *news_acts]:
        idx = next((i for i, cur in enumerate(merged) if _same_activity(cur, act)), None)
        if idx is None:
            merged.append(act)
        else:
            merged[idx] = _merge_pair(merged[idx], act)
    merged.sort(key=lambda a: a.start)
    return merged


def _as_bj(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(tz=SERVER_TZ)
    return dt.replace(tzinfo=SERVER_TZ) if dt.tzinfo is None else dt.astimezone(SERVER_TZ)


def is_open_or_opening_today(act: AkActivity, now: datetime) -> bool:
    """True if `act` opens today or is currently running at `now` (Beijing clock)."""
    now_bj = _as_bj(now)
    start_bj = _as_bj(act.start)
    end_bj = (
        _as_bj(act.end)
        if act.end is not None
        else start_bj + timedelta(days=DEFAULT_ACTIVITY_SPAN_DAYS)
    )
    return start_bj.date() <= now_bj.date() and now_bj < end_bj


def _recorded_ids(store) -> set[str]:
    out: set[str] = set()
    marks = store.section("marks")
    for k, val in marks.items():
        if not k.startswith("ak_activity:") or k == NEWS_POLL_MARK:
            continue      # 官网节流时刻那一条不是活动
        out.add(k.removeprefix("ak_activity:"))
        if isinstance(val, dict):
            for alias in val.get("ids") or ():
                if isinstance(alias, str) and alias:
                    out.add(alias)
            name = str(val.get("name") or "")
            start_s = str(val.get("start") or "")
            if name and len(start_s) >= 10:
                norm = _norm_name(name)
                if norm:
                    out.add(f"name:{norm}@{start_s[:10]}")
    return out


def already_notified(store, act: AkActivity) -> bool:
    """True if any alias of `act` is already recorded in state.json marks."""
    seen = _recorded_ids(store)
    return bool(set(act.all_ids()) & seen)


def mark_notified(store, act: AkActivity, now: datetime) -> None:
    """Persist `act` and all its aliases in state.json `marks["ak_activity:<id>"]`."""
    now_bj = now.astimezone(SERVER_TZ)
    store.set("marks", f"ak_activity:{act.activity_id}", {
        "name": act.name,
        "kind": act.kind,
        "rerun": act.rerun,
        "start": act.start.astimezone(SERVER_TZ).isoformat(timespec="seconds"),
        "end": act.end.astimezone(SERVER_TZ).isoformat(timespec="seconds") if act.end else "",
        "ids": list(act.all_ids()),
        "source": act.source,
        "notified_at": now_bj.isoformat(timespec="seconds"),
    })


def format_notice(act: AkActivity, now: datetime) -> tuple[str, str]:
    """Unified plain-Chinese (title, body) for both WeCom group and friend WeChat."""
    now_bj = _as_bj(now)
    start_bj = _as_bj(act.start)
    start_txt = f"{start_bj:%m-%d %H:%M}（北京时间）"
    end_txt = f"{_as_bj(act.end):%m-%d %H:%M}（北京时间）" if act.end else ""
    opening_today = start_bj > now_bj
    body = texts.ak_activity_open_body(
        act.name,
        act.kind,
        start_txt,
        end_txt=end_txt,
        rerun=act.rerun,
        opening_today=opening_today,
    )
    return texts.AK_ACTIVITY_OPEN, body


def friend_details(act: AkActivity) -> dict:
    """The friend event's structured fields (friend_events.emit_arknights_activity_open)."""
    def iso(dt):
        return _as_bj(dt).strftime("%Y-%m-%d %H:%M") if dt is not None else None
    missing = [x for x, ok in (("活动名", act.name), ("活动类型", act.kind), ("结束时间", act.end)) if not ok]
    return {"name": act.name, "kind": act.kind, "rerun": bool(act.rerun),
            "start": iso(act.start), "end": iso(act.end), "source": act.source,
            "missing": missing}


def _stored_poll_at(store) -> float | None:
    """state.json 里记的上次拉官网时刻（unix 秒）；没记、记坏了、读不出来都是 None。"""
    if store is None:
        return None
    try:
        val = store.get("marks", NEWS_POLL_MARK)
    except Exception:  # noqa: BLE001 - 状态文件读不出来时照常节流（只是不跨重启）
        return None
    at = val.get("at") if isinstance(val, dict) else None
    try:
        return float(at) if at is not None else None
    except (TypeError, ValueError):
        return None


def _store_poll_at(store, at: float) -> None:
    """把这次拉官网的时刻写进 state.json；写不进去只记日志（内存里的节流照样生效）。"""
    if store is None:
        return
    try:
        store.set("marks", NEWS_POLL_MARK, {
            "at": round(at, 3),
            "when": datetime.fromtimestamp(at, tz=SERVER_TZ).isoformat(timespec="seconds"),
        })
    except Exception:  # 记不下来最多是重启后多拉一次，不能挡住提醒本身
        log.info("没能把这次拉方舟官网的时刻记进状态文件，重启后可能会提前再拉一次", exc_info=True)


def _should_poll_news(state_key: str, *, get, force_news: bool, store=None,
                      wall: float | None = None) -> bool:
    """这一跳要不要去官网拉活动列表（每 NEWS_CHECK_INTERVAL_S 最多一次）。

    两层节流：进程内按单调时钟记（不怕改系统时间）；同时把时刻写进 state.json，
    中继重启后读回来接着算，重启再多也不会一启动就去拉（D-49）。
    存下的时刻比现在还晚太多（时钟拨乱了）就当没记过。传了 get（测试/手动）、或
    force_news 时照拉；ARK_AK_ACTIVITY_NO_NET=1 时一律不拉。"""
    if get is not None:
        return True
    if os.environ.get("ARK_AK_ACTIVITY_NO_NET") == "1":
        return False
    now_m = time.monotonic()
    now_w = time.time() if wall is None else wall
    if not force_news:
        last = _last_news_poll.get(state_key)
        if last is not None and now_m - last < NEWS_CHECK_INTERVAL_S:
            return False
        stored = _stored_poll_at(store)
        if stored is not None and stored - now_w <= NEWS_POLL_FUTURE_SLACK_S \
                and now_w - stored < NEWS_CHECK_INTERVAL_S:
            # 重启前刚拉过：按那次的时刻接着等，把剩下的等待换算到单调时钟上
            _last_news_poll[state_key] = now_m - max(0.0, now_w - stored)
            return False
    _last_news_poll[state_key] = now_m
    _store_poll_at(store, now_w)
    return True


def _note_news_failed(state_key: str, store=None, wall: float | None = None) -> None:
    """这次官网没拉成：把节流时刻往前挪，NEWS_RETRY_AFTER_FAIL_S 秒后就再试一次，
    不用干等满 30 分钟（内存与 state.json 两处一起挪）。"""
    back = NEWS_CHECK_INTERVAL_S - NEWS_RETRY_AFTER_FAIL_S
    _last_news_poll[state_key] = time.monotonic() - back
    _store_poll_at(store, (time.time() if wall is None else wall) - back)


def _emit_friend_activity(eng, act: AkActivity, title: str, body: str, now_bj: datetime,
                          friend_post=None, friend_sync: bool = False) -> None:
    try:
        from ark_relay.features import friend_events  # noqa: PLC0415
        friend_events.emit_arknights_activity_open(
            eng.cfg,
            activity_id=act.activity_id,
            title=title,
            text=body,
            details=friend_details(act),
            now=now_bj,
            post=friend_post,
            sync=friend_sync,
        )
    except Exception:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("明日方舟活动好友提醒入队失败（%s）", act.activity_id, exc_info=True, extra=errwatch.no_hold())


def step(eng, now: datetime | None = None, *, cache_path: Path | None = None,
         get=None, post_text=None, force_news: bool = False,
         friend_post=None, friend_sync: bool = False) -> list[AkActivity]:
    """Check for newly opened Arknights activities, notify group + friend queue once each."""
    from ark_relay.features import hardlock  # noqa: PLC0415
    sd = getattr(eng.cfg, "state_dir", None) or getattr(getattr(eng, "state", None), "dir", None)
    if hardlock.active(sd, "relay") or hardlock.active(sd, "wechat"):
        return []
    now_bj = _as_bj(now)
    cache_acts = read_local_activities(
        getattr(eng.cfg, "automas_dir", None),
        maa_dir=getattr(eng.cfg, "maa_dir", None),
        cache_path=cache_path,
    )
    news_acts: list[AkActivity] = []
    state_key = str(getattr(eng.cfg, "state_dir", ""))
    store = getattr(getattr(eng, "state", None), "store", None)
    if _should_poll_news(state_key, get=get, force_news=force_news, store=store):
        try:
            news_acts = fetch_official_activities(get=get, post_text=post_text)
        except Exception as exc:  # noqa: BLE001 - local MAA source still works when news API fails
            log.debug("拉取明日方舟官网活动列表失败（%s: %s），%d 秒后再试",
                      type(exc).__name__, exc, int(NEWS_RETRY_AFTER_FAIL_S))
            log.info("拉取明日方舟官网活动列表失败，本轮仅用本地活动表，%d 秒后再试",
                        int(NEWS_RETRY_AFTER_FAIL_S), exc_info=True)
            if get is None:
                _note_news_failed(state_key, store)
    all_acts = merge_activities(cache_acts, news_acts)
    notified: list[AkActivity] = []
    for act in all_acts:
        if not is_open_or_opening_today(act, now_bj):
            continue
        if already_notified(eng.state.store, act):
            continue
        title, body = format_notice(act, now_bj)
        errs = eng.notifier.send_group(title, body)
        if errs:
            log.debug("明日方舟活动开启提醒没送到群（%s），下轮重试：%s", "；".join(errs), act.name)
            log.info("明日方舟活动开启提醒没送到群，下轮重试：%s", act.name)
            continue
        mark_notified(eng.state.store, act, now_bj)
        _emit_friend_activity(eng, act, title, body, now_bj,
                              friend_post=friend_post, friend_sync=friend_sync)
        log.info("🎉 已推送明日方舟活动开启提醒：%s（%s，来源：%s）",
                 act.name, act.activity_id, act.source)
        notified.append(act)
    return notified


_PERMANENT_STAGE_PREFIXES = frozenset({"LS", "CE", "AP", "CA", "SK", "PR", "TR", "JT"})
_MAINLINE_RE = re.compile(r"^(?:[SHMR]?\d{1,2}|JT8|TR)-\d{1,2}(?:-\w+)?$", re.I)
_EXT_STAGE_CODE = re.compile(r"^(?:SSReopen-[A-Z]{2,4}|[A-Z]{2,4}-(?:EX-|MO-|TR-|S-)?\d{1,2})$", re.I)
_STAGE_CACHE_KEEP_DAYS = 60


def is_candidate_event_stage(stage: str) -> bool:
    """True when `stage` looks like a time-limited Arknights event stage rather than 1-7/mainline/permanent."""
    code = str(stage or "").strip().upper()
    if not code or code in ("-", "*", "1-7", "ANNIHILATION"):
        return False
    if _MAINLINE_RE.match(code):
        return False
    prefix = code.split("-", 1)[0]
    return prefix not in _PERMANENT_STAGE_PREFIXES


def _extract_entry_stages(node: dict[str, Any]) -> tuple[str, ...]:
    raw = node.get("Stages")
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        for val in (item.get("Value"), item.get("Display")):
            s = str(val or "").strip().upper()
            if s and _EXT_STAGE_CODE.match(s) and s not in out:
                out.append(s)
    return tuple(out)


def read_stage_entries(automas_dir: Path | None, *, maa_dir: Path | None = None,
                       cache_path: Path | None = None) -> list[dict[str, Any]]:
    """Read local `StageActivityV2.json` entries with end times and normalized stage codes."""
    path = _activity_file(automas_dir, maa_dir, cache_path)
    if path is None:
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.debug("MAA 活动关卡表 %s 读不了（%s: %s），活动结束时间这次按本地备份判",
                  path, type(exc).__name__, exc)
        log.info("MAA 活动关卡表读不出来，活动结束时间这次改按本地备份判", exc_info=True)
        return []
    side_story = ((data.get("Official") if isinstance(data, dict) else None) or {}).get("sideStoryStage")
    if not isinstance(side_story, dict):
        return []
    entries: list[dict[str, Any]] = []
    for _key, node, start, end, _tip, name in _side_story_entries(side_story):
        stages = _extract_entry_stages(node)
        if stages:
            entries.append({"name": name, "start": start, "end": end, "stages": stages})
    return entries


def _stage_prefix(code: str) -> str:
    """Extract non-permanent event prefix (e.g. 'DS' from 'DS-2'), or ''."""
    if not code or "-" not in code or code.startswith("SSREOPEN-"):
        return ""
    prefix = code.split("-", 1)[0]
    return "" if prefix in _PERMANENT_STAGE_PREFIXES else prefix


def _sync_stage_expiry_cache(state_dir, entries: list[dict[str, Any]], cur: datetime) -> dict[str, dict[str, str]]:
    """Persist seen stage -> {name, end} into updates.ak_activity_stages so rotation cannot erase expiries."""
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    store = StateStore(state_dir)
    raw = store.get("updates", "ak_activity_stages")
    cached: dict[str, dict[str, str]] = {}
    cutoff = cur - timedelta(days=_STAGE_CACHE_KEEP_DAYS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if not isinstance(v, dict):
                continue
            dt = _parse_maa_time(str(v.get("end") or ""), 8)
            if dt is not None and dt >= cutoff:
                cached[str(k).upper()] = {"name": str(v.get("name") or k), "end": dt.isoformat(timespec="seconds")}
    updated = dict(cached)

    def keep_latest(key: str, name: str, end: datetime) -> None:
        # `end` replaces the kept expiry of `key` unless that one is later.
        prev = updated.get(key)
        prev_dt = _parse_maa_time(prev.get("end", ""), 8) if isinstance(prev, dict) else None
        if prev_dt is None or _as_bj(end) >= prev_dt:
            updated[key] = {"name": name, "end": _as_bj(end).isoformat(timespec="seconds")}
    for ent in entries:
        end = ent.get("end")
        if end is None or end < cutoff:
            continue
        for st in ent["stages"]:
            keep_latest(st, ent["name"], end)
            pref = st.split("-", 1)[1] if st.startswith("SSREOPEN-") else _stage_prefix(st)
            if pref:
                keep_latest(f"{pref}:*", ent["name"], end)
    if updated != raw:
        store.set("updates", "ak_activity_stages", updated)
    return updated


def _entry_matches_stage(code: str, stages: tuple[str, ...]) -> bool:
    if code in stages:
        return True
    if prefix := _stage_prefix(code):
        if f"SSREOPEN-{prefix}" in stages:
            return True
        if any(s.startswith(f"{prefix}-") for s in stages):
            return True
    return False


def expired_stage_info(stage: str, automas_dir: Path | None, *, maa_dir: Path | None = None,
                       state_dir=None, now: datetime | None = None,
                       cache_path: Path | None = None) -> dict[str, Any] | None:
    """Return {'stage', 'name', 'end'} if `stage` belongs to an ended event; None if active/unknown/permanent."""
    code = str(stage or "").strip().upper()
    if not is_candidate_event_stage(code):
        return None
    cur = _as_bj(now)
    entries = read_stage_entries(automas_dir, maa_dir=maa_dir, cache_path=cache_path)
    cached: dict[str, dict[str, str]] = {}
    if state_dir:
        try:
            cached = _sync_stage_expiry_cache(state_dir, entries, cur)
        except Exception as exc:  # noqa: BLE001 - unreadable cache falls back to local entries
            log.debug("活动关卡结束时间本地备份读写失败（%s: %s）", type(exc).__name__, exc)
            log.info("活动关卡结束时间本地备份读写失败，这次只按 MAA 自己的活动表判", exc_info=True)
            cached = {}
    matched = [e for e in entries if _entry_matches_stage(code, e["stages"])]
    if matched:
        if any(e["end"] is None or cur < _as_bj(e["end"]) for e in matched):
            return None
        latest = max(matched, key=lambda e: _as_bj(e["end"]))
        return {"stage": code, "name": latest["name"], "end": _as_bj(latest["end"])}
    keys = [code]
    if prefix := _stage_prefix(code):
        keys.extend((f"SSREOPEN-{prefix}", f"{prefix}:*"))
    for k in keys:
        row = cached.get(k)
        if not isinstance(row, dict):
            continue
        end_dt = _parse_maa_time(str(row.get("end") or ""), 8)
        if end_dt is not None and cur >= end_dt:
            return {"stage": code, "name": str(row.get("name") or code), "end": end_dt}
    return None


_users_said: set = set()   # the unreadable-users reason said (engine runs this every tick)


def _active_fixed_maa_users(automas_dir: Path, mas_get=None) -> list[dict[str, Any]]:
    """The Stage view (mastercfg.info_view) of every running MAA user on a fixed stage."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    from ark_relay.features import stagegate  # noqa: PLC0415
    users, err_type, err_msg = stagegate._resolve_maa_users(Path(automas_dir) / "config", mas_get=mas_get)
    if users is None:
        why = f"{err_msg}，{err_type}" if err_type else err_msg
        if why not in _users_said:
            _users_said.add(why)
            log.info("活动过期切关：读不到 MAA 的用户设置（%s），读到之前不查", why)
        return []
    _users_said.clear()
    out: list[dict[str, Any]] = []
    for u in users:
        info = mastercfg.info_view(u)
        if info.get("StageMode", "Fixed") == "Fixed":
            out.append(info)
    return out


def fallback_expired_stage(cfg, notifier=None, *, now: datetime | None = None,
                           mas_get=None, apply_cmd=None,
                           cache_path: Path | None = None) -> tuple[bool, str]:
    """If MAA fixed stage points at an ended activity, switch back to 1-7 and zero medicine."""
    automas_dir = getattr(cfg, "automas_dir", None)
    sd = getattr(cfg, "state_dir", None)
    if not automas_dir:
        return False, ""
    from ark_relay.features import commands, hardlock  # noqa: PLC0415
    if sd and hardlock.active(sd):
        return False, ""
    cur = _as_bj(now)
    maa_dir = getattr(cfg, "maa_dir", None)
    entries = read_stage_entries(Path(automas_dir), maa_dir=maa_dir, cache_path=cache_path)
    if sd and entries:
        try:
            _sync_stage_expiry_cache(sd, entries, cur)
        except Exception as exc:  # noqa: BLE001 - the check below still reads MAA's own table
            log.debug("同步活动关卡结束时间本地备份失败（%s: %s）", type(exc).__name__, exc)
            log.info("同步活动关卡结束时间本地备份失败", exc_info=True)
    users = _active_fixed_maa_users(Path(automas_dir), mas_get=mas_get)
    if not users:
        return False, ""
    exec_cmd = apply_cmd or (lambda c: commands.apply_for_cfg(cfg, c))
    switched: list[str] = []
    errs: list[str] = []

    def run(cmd: dict, done: str, failed: str) -> None:
        # One command: `done` into switched when it went through, else 「<failed>（<why>）」 into errs.
        ok, msg = exec_cmd(cmd)
        if ok:
            switched.append(done)
        else:
            errs.append(f"{failed}（{msg}）")
    first_exp: dict[str, Any] | None = None
    for info in users:
        exp_main = expired_stage_info(str(info.get("Stage") or ""), Path(automas_dir),
                                      maa_dir=maa_dir, state_dir=sd, now=cur, cache_path=cache_path)
        exp_alts: list[tuple[str, dict[str, Any]]] = []
        for alt in ("Stage_1", "Stage_2", "Stage_3"):
            val = str(info.get(alt) or "").strip()
            if val and val != "-":
                if exp_alt := expired_stage_info(val, Path(automas_dir), maa_dir=maa_dir,
                                                 state_dir=sd, now=cur, cache_path=cache_path):
                    exp_alts.append((alt, exp_alt))
        if not exp_main and not exp_alts:
            continue
        if exp_main:
            first_exp = first_exp or exp_main
            run({"action": "set_stage", "value": "1-7", "confirmed": True},
                f"{exp_main['stage']} → 1-7", "切主关卡失败")
            run({"action": "set_medicine", "value": 0, "confirmed": True}, "理智药 → 0", "理智药清零失败")
        for alt, exp_alt in exp_alts:
            first_exp = first_exp or exp_alt
            run({"action": "set_config", "script": "MAA",
                 "path": f"Stage.{alt}", "value": "-", "confirmed": True},
                f"备选关卡 {alt[-1]}（{exp_alt['stage']}）→ 清空", f"清备选关卡 {alt[-1]} 失败")
    if first_exp is None:
        return False, ""
    end_txt = config.both_clocks(first_exp["end"])
    if errs:
        why = "；".join(errs)
        log.warning("活动「%s」已于 %s 结束，自动把明日方舟过期关卡切回 1-7 没全改好：%s",
                    first_exp["name"], end_txt, why)
        return False, why
    detail = "，".join(switched)
    log.info("活动「%s」已于 %s 结束，已自动切回保底关：%s", first_exp["name"], end_txt, detail)
    if notifier is not None:
        body = (f"活动「{first_exp['name']}」已于 {end_txt} 结束。\n"
                f"已自动把明日方舟改回保底设置：{detail}。")
        notifier.send(texts.AK_STAGE_EXPIRED_FALLBACK, body, alert=False)
    return True, detail
