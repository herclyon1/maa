"""Wuthering Waves past banners and maintenance windows, read from Kuro BBS
news and the official site's article index."""
from __future__ import annotations

import json
import re
import html
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.features import banners as hub
from ark_relay.core.config import SERVER_TZ, quarantine_corrupt_file
from ark_relay.core.desktop import _subseq_miss
from ark_relay.features.banners import record_history, _UA_BROWSER, log, _stamps, Trace, Banner, crosscheck_fix, newest_version, _SWAP, upcoming
from ark_relay.features.needtable import (
    ForbiddenOverseasError,
    is_allowed_domestic_url,
    open_domestic_url,
)

_WW_HIST_TITLE = re.compile(r"^[\[「<《]([^\]」>》]+)[\]」>》](角色|武器)(?:活动|联动|忆旅)?唤取(?:——「([^」]+)」概率UP)?")


def _load_json_cache(cache_f: Path, what: str, unq_msg: str) -> "tuple[dict, bool]":
    try:
        loaded = json.loads(cache_f.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"{cache_f.name} root is not a JSON object")
        return loaded, True
    except FileNotFoundError:
        return {}, True
    except ValueError:
        if (quarantined := quarantine_corrupt_file(cache_f)) is None:
            log.warning(unq_msg)
            return {}, False
        log.debug("%s缓存已隔离为 %s", what, quarantined.name)
        log.warning("%s本地记录内容损坏，已隔离旧文件后重新积累", what)
        return {}, True
    except OSError:
        log.warning("%s本地记录读不出来，本次不覆写原文件", what, exc_info=True)
        return {}, False


def _subseq_edit_within(want: str, text: str, max_miss: int) -> bool:
    """True if `want` matches any substring of `text` within Levenshtein edit distance `<= max_miss`
    (handles mixed substitution + deletion OCR errors like '沙与泪的晨曲' -> '沁与泪晨曲')."""
    m = len(want)
    if m == 0:
        return True
    # Semi-global DP: free start/end position in `text` (row 0 = all zeros)
    prev = [0] * (len(text) + 1)
    for i, wc in enumerate(want, 1):
        cur = [i] + [0] * len(text)
        row_min = i
        for j, tc in enumerate(text, 1):
            cost = 0 if wc == tc else 1
            v = min(
                prev[j] + 1,          # deletion from want
                cur[j - 1] + 1,       # insertion into text
                prev[j - 1] + cost,   # match / substitution
            )
            cur[j] = v
            if v < row_min:
                row_min = v
        if row_min > max_miss:
            return False
        prev = cur
    return min(prev) <= max_miss


def _fuzzy_name_in(want: str, text: str, max_miss: int) -> bool:
    """在 OCR 行里宽松匹配池名（支持最多 max_miss 个错字替换/漏字/多字组合），替代跨模块私有引用 desktop._name_in。"""
    if not want:
        return False
    if want in text:
        return True
    if max_miss <= 0:
        return False
    n = len(want)
    if any(sum(a != b for a, b in zip(want, text[i:i + n], strict=True)) <= max_miss for i in range(max(0, len(text) - n + 1))):
        return True
    if len(text) >= n - max_miss and _subseq_miss(text, want, max_miss):
        return True
    return len(text) >= max(1, n - max_miss) and _subseq_edit_within(want, text, max_miss)


def _safe_dt(*parts: int, what: str = "时间") -> "datetime | None":
    try:
        return datetime(*parts)
    except ValueError:
        log.info("鸣潮公告里的%s不合法（%s），已跳过", what, parts)
        return None


def _maint_span(article_json: str) -> "tuple[datetime, datetime] | None":
    """(start, end) from a 「版本更新维护预告」 article's JSON text, or None."""
    if not (w := _WW_MAINT.search(hub._html_plain_text(json.loads(article_json).get("articleContent") or ""))):
        return None
    g = [int(x) for x in w.groups()]
    start, end = _safe_dt(*g[:5], what="维护开始时间"), _safe_dt(*g[5:], what="维护结束时间")
    return (start, end) if start is not None and end is not None else None


def wuwa_maint_window(articles: list, article_text, ver: str) -> "tuple[datetime, datetime] | None":
    """Version `ver`'s update maintenance window off the site's notice, any date
    (`wuwa_maintenance` only looks forward). `article_text(id)` is the article JSON text."""
    pat = rf"(?<![\d.]){re.escape(ver)}版本更新维护预告"
    return next((w for a in articles or [] if re.search(pat, str(a.get("articleTitle") or ""))
                 and (w := _maint_span(article_text(a.get("articleId"))))), None)


def _kuro_rows(events: list, keep, bad_msg: str) -> "list[tuple[datetime, str, str]]":
    """(published, post id, title) of each 库街区 event that `keep(published, title)`
    accepts; events whose publish time does not read are counted into one INFO `bad_msg`."""
    rows, bad_ts = [], 0
    for e in events or []:
        title = str(e.get("postTitle") or "").replace("\xa0", " ")
        try:
            at = datetime.fromtimestamp(int(e.get("publishTime")) / 1000, tz=SERVER_TZ).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError, OSError):
            bad_ts += 1
            continue
        if keep(at, title):
            rows.append((at, str(e.get("postId") or ""), title))
    if bad_ts:
        log.info(bad_msg, bad_ts)
    return rows


def wuwa_history(events: list, detail_of, articles: list, article_text, now: datetime) -> "list[dict]":
    """Every ended period still readable, oldest first: {ver, part, pools, weapons,
    start, start_how, end, where}."""
    rows = sorted(_kuro_rows(events, lambda _at, title: "唤取" in title and "【" not in title,
                             "鸣潮历史唤取列表里有 %d 条发布时间格式异常，已跳过"))
    wins = {mv.group(1): w for a in articles or []
            if (mv := re.search(r"(\d+\.\d+)版本更新维护预告", str(a.get("articleTitle") or "")))
            and (w := wuwa_maint_window(articles, article_text, mv.group(1)))}
    halves: "dict[tuple, dict]" = {}
    for _at, pid, title in rows:
        if not (m := _WW_GACHA_SPAN.search(_kuro_text(detail_of(pid)))):
            continue
        g = m.groups()
        end = _safe_dt(*map(int, g[6:]), what="历史卡池结束时间")
        start = _safe_dt(*map(int, g[:5]), what="历史卡池开始时间") if g[0] else None
        if end is None or (g[0] and start is None):
            continue
        h = halves.setdefault((g[5] or start, end), {"ver": g[5], "part": "第一期" if g[5] else "第二期",
                              "pools": [], "weapons": [], "start": start,
                              "start_how": "公告原文" if start else "", "end": end, "where": []})
        h["where"].append(_KURO_POST_URL.format(id=pid))
        if tm := _WW_HIST_TITLE.match(title):
            h["pools" if tm.group(2) == "角色" else "weapons"].append(tm.group(1))
    out = []
    for h in halves.values():
        if h["end"] >= now:
            continue
        if h["start"] is None and h["ver"] in wins:
            w = wins[h["ver"]]
            h["start"], h["start_how"] = w[1], f"{h['ver']}版本更新维护 {w[0]:%m-%d %H:%M}～{w[1]:%H:%M} 结束后开"
        if not h["ver"]:
            before = [v for v, w in wins.items() if h["start"] and w[1] <= h["start"]]
            h["ver"] = max(before, key=lambda v: wins[v][1]) if before else "1.0"
        out.append(h)
    return sorted(out, key=lambda h: (h["end"], h["start"] or h["end"]))


def update_wuwa_history(state_dir, now: datetime, get=None, article_get=None, budget: int = 80
                        ) -> "tuple[list[dict], list[str]]":
    """Read the ended Wuthering Waves periods and record them into `banners/ww-notices.json`.
    Corrupt/unreadable cache files are never silently overwritten with empty dicts."""
    from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
    get = get or _kuro_default
    article_get = article_get or (lambda u: hub._text(u, _UA_BROWSER))
    cache_f = Path(state_dir) / "banners" / "ww-notices.json"
    cache, can_write_cache = _load_json_cache(cache_f, "鸣潮卡池历史", "鸣潮卡池历史本地记录损坏且无法隔离备份，本次不覆写原文件")
    texts = cache.setdefault("text", {}) if isinstance(cache.get("text"), dict) else {}
    art_texts = cache.setdefault("articles", {}) if isinstance(cache.get("articles"), dict) else {}
    cache["text"], cache["articles"] = texts, art_texts
    events = (kuro_checked(get(_KURO_NEWS, {"gameId": 3, "eventType": 3, "pageSize": 1000}), "唤取公告列表")
              .get("data") or {}).get("list") or []
    gacha = sorted((e for e in events if "唤取" in str(e.get("postTitle") or "")), key=lambda e: -int(e.get("publishTime") or 0))
    articles = [a for a in json.loads(article_get(_WW_SITE_ARTICLES)) if "版本更新维护预告" in str(a.get("articleTitle") or "")]
    try:
        for a in articles:
            if (aid := str(a.get("articleId"))) not in art_texts and budget > 0:
                budget -= 1
                art_texts[aid] = hub._html_plain_text(json.loads(article_get(_WW_SITE_ARTICLE.format(id=a.get("articleId")))).get("articleContent") or "")
        for e in gacha:
            if (pid := str(e.get("postId"))) not in texts and budget > 0:
                budget -= 1
                texts[pid] = _kuro_text(_kuro_detail(get, pid))
    finally:
        if can_write_cache:
            cache_f.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(cache_f, json.dumps(cache, ensure_ascii=False))
    hist = wuwa_history([e for e in gacha if str(e.get("postId")) in texts],
                        lambda pid: {"postContent": [{"contentType": 1, "content": texts[pid]}]},
                        [a for a in articles if str(a.get("articleId")) in art_texts],
                        lambda aid: json.dumps({"articleContent": art_texts[str(aid)]}), now)
    return hist, record_history(state_dir, "鸣潮", [h for h in hist if h.get("start") and h.get("end")])


# 鸣潮官网静态资讯目录（mc.kurogames.com/main/news 渲染源）：纯 JSON 列表，国内直连零风控，
# 兼容 articleType 51（新闻/版本资讯/PV）与 52（公告/维护/卡池活动）等所有类型。
_WW_SITE_ARTICLES = "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"


_WW_SITE_ARTICLE = "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{id}.json"
_WW_SITE_POST_URL = "https://mc.kurogames.com/main/news/detail/{id}"
_WW_SITE_DIM_RE = re.compile(r"^\s*(\d+)")
_WW_MAINT = re.compile(r"更新维护时间[：:\s]*(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2})\s*[~～-]\s*(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2})")


def wuwa_site_post(articles: list, ver: "str | None", now: datetime) -> "tuple[str, str, datetime] | None":
    """从鸣潮官网 ArticleMenu.json 列表里找出截至 `now` 最新一篇「版本资讯」文章。

    兼容 articleType 51（新闻）和 52（公告）等所有类型，避免官方调整分类后漏读；
    返回 (articleId, 标题, 发布时间)，未找到返回 None。
    """
    best, bad_ts = None, 0
    ver_pat = re.compile(rf"(?<![\d.]){re.escape(ver)}版本") if ver else None
    for a in articles or []:
        if not isinstance(a, dict):
            continue
        title = str(a.get("articleTitle") or "").replace("\xa0", " ").strip()
        if "版本资讯" not in title or (ver_pat and not ver_pat.search(title)):
            continue
        try:
            at = datetime.strptime(str(a.get("startTime") or a.get("createTime"))[:19], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            bad_ts += 1
            continue
        if (aid := str(a.get("articleId") or "").strip()) and at <= now and (best is None or at > best[2]):
            best = (aid, title, at)
    if bad_ts:
        log.info("鸣潮官网文章列表里有 %d 篇版本资讯发布时间解析失败，已跳过", bad_ts)
    return best


_WW_SITE_IMG_DOMAINS = ("kurogame.com", "kurogames.com", "kurobbs.com", "aki-game.com")


def _site_images(article_html: str) -> "list[tuple[str, int, int]]":
    """用 selectolax (Lexbor HTML5) 从鸣潮官网文章正文提取海报图片 [(https 地址, 宽, 高)]。

    仅接受库洛官方国内图床域名（自动拒绝境外站点与未知外部图链）；
    若 img 标签带 width/height 则按原值传给长图筛子（自动跳过封面横图/方图）；
    若 HTML 没写宽高则兜底标记为 (1, 3) 交由后续 OCR 判断，避免漏掉合法长海报。
    """
    from selectolax.lexbor import LexborHTMLParser  # noqa: PLC0415

    out, seen = [], set()
    for img in LexborHTMLParser(article_html or "").css("img"):
        if not (url := (img.attributes.get("src") or "").strip()):
            continue
        # 官网正文常见协议相对地址 //media-cdn... 以及明文 http://，统一规范为 https://
        url = ("https:" + url) if url.startswith("//") else ("https://" + url[7:]) if url.lower().startswith("http://") else url
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
        if (url in seen or not is_allowed_domestic_url(url) or not host
                or not any(host == dom or host.endswith("." + dom) for dom in _WW_SITE_IMG_DOMAINS)):
            continue
        seen.add(url)
        w, h = (int(m.group(1)) if (m := _WW_SITE_DIM_RE.match(str(img.attributes.get(k) or ""))) else 0 for k in ("width", "height"))
        out.append((url, 1, 3) if w == 0 and h == 0 else (url, w, h))
    return out


def _site_poster(ver: "str | None", now: datetime, site=None):
    """鸣潮三门瀑布二门：从鸣潮官网 ArticleMenu.json + article/{id}.json 拉取版本资讯长图。

    `site` 可传：
    - None / True：默认走 hub._text 拉取 ArticleMenu.json 与正文 JSON；
    - list：直接复用外层已拉过的 ArticleMenu 列表，省一次网络请求；
    - callable：自定义 get(url) -> str（便于测试注入）；
    - (articles_list, get_fn) 二元组：同时复用列表与自定义拉取器。
    """
    articles, get = site if isinstance(site, tuple) and len(site) == 2 else (site if isinstance(site, list) else None, site if callable(site) else None)
    get = get or (lambda u: hub._text(u, _UA_BROWSER))
    if articles is None:
        if not isinstance(articles := json.loads(get(_WW_SITE_ARTICLES)), list):
            log.debug("鸣潮官网文章目录返回的不是列表：%s", json.dumps(articles, ensure_ascii=False)[:300])
            raise ValueError("鸣潮官网文章目录返回的不是列表")
    if not (hit := wuwa_site_post(articles, ver, now)):
        log.info("鸣潮官网文章列表里没找到 %s 版本资讯帖（共 %d 篇）", ver or "当期", len(articles))
        return None
    aid, title, _at = hit
    if not isinstance(detail := json.loads(get(_WW_SITE_ARTICLE.format(id=aid))), dict):
        log.debug("鸣潮官网文章 %s 返回的不是对象：%s", aid, json.dumps(detail, ensure_ascii=False)[:300])
        raise ValueError("鸣潮官网文章正文返回的不是对象")
    return _WW_SITE_POST_URL.format(id=aid), title, _site_images(str(detail.get("articleContent") or ""))


def wuwa_maintenance(articles: list, now: datetime, get=None) -> "tuple[str, datetime, datetime] | None":
    """The next version's maintenance window from the official site's
    「X版本更新维护预告」 post (published about a week ahead: 3.6's on 08-13 for
    08-20): (version label, maintenance start, maintenance end). None until it is
    posted or once the window has passed.
    """
    return got if (got := wuwa_maint_notice(articles, now, get)) and got[2] > now else None


def wuwa_maint_notice(articles: list, now: datetime, get=None) -> "tuple[str, datetime, datetime] | None":
    """The newest 「X版本更新维护预告」 posted by `now` (naive, server clock) and
    the window it gives, passed or not: (version label, start, end). None when
    there is no such post or its body has no window. Also read by
    maintenance.wuwa_window.
    """
    get = get or (lambda u: hub._text(u, _UA_BROWSER))
    cands, bad_ts = [], 0
    for a in articles or []:
        if m := re.search(r"(\d+\.\d+)版本更新维护预告", str(a.get("articleTitle") or "")):
            try:
                at = datetime.strptime(str(a.get("startTime") or a.get("createTime"))[:19], "%Y-%m-%d %H:%M:%S")
            except (ValueError, TypeError):
                bad_ts += 1
                continue
            if at <= now:
                cands.append((at, m.group(1), a.get("articleId")))
    if bad_ts:
        log.info("鸣潮官网维护预告列表里有 %d 篇发布时间解析失败，已跳过", bad_ts)
    if not cands:
        return None
    _at, ver, aid = max(cands)
    return (ver, *w) if (w := _maint_span(get(_WW_SITE_ARTICLE.format(id=aid)))) else None


_KURO = "https://api.kurobbs.com"
_KURO_NEWS = "/forum/companyEvent/findEventList"
_KURO_POST = "/forum/getPostDetail"
_KURO_BBS_HDR = {"source": "h5", "version": "2.5.0", "devCode": "ark-relay"}
_KURO_POST_URL = "https://www.kurobbs.com/mc/post/{id}"
_WW_POSTER_SPAN = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2})[:：](\d{2})[~～\-—一至、]*"
                             r"(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2})[:：](\d{2})")


_WW_PREVIEW_DATE = re.compile(
    r"(\d+\.\d+)版本(?:「[^」]+」)?(?:将于)?(\d{1,2})月(\d{1,2})日(?:即将更新|正式开启|正式上线|更新|开启)"
)
_WW_PREV_P1 = re.compile(r"第一(?:期|阶段|階段)")
_WW_PREV_P2 = re.compile(r"第二(?:期|阶段|階段)")
_WW_PREV_STOP = re.compile(r"全新武器|武器活动|武器活動|联动|聯動")
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")


def _clean_preview_label(text: str, *, allow_one: bool = False) -> str:
    s = re.sub(r"[\s·・•‧\-\u3000]+", lambda m: "·" if any(c in m.group(0) for c in "·・•‧") else "", str(text or ""))
    s = s.strip("·、，。！？：；“”‘’\"'()（）[]【】<>《》/\\|_+=~`")
    body = s.replace("·", "")
    if not body or len(_CJK_CHAR.findall(body)) != len(body) or len(body) < (1 if allow_one else 2) or len(s) > 16:
        return ""
    return _one_dot(s)


def _merge_card_lines(lines: list) -> list:
    """同一卡片被 OCR 拆成左右紧挨两段时合回一段，卡片之间大间距不合并。"""
    out = []
    for ln in sorted(lines, key=lambda x: (x.y, x.x)):
        txt = str(ln.text or "").replace(" ", "")
        if not txt:
            continue
        if out:
            prev = out[-1]
            same_y = abs(ln.y - prev[1]) <= max(prev[3], ln.h, 1) // 2 + 4
            gap = ln.x - (prev[0] + prev[2])
            if same_y and -10 <= gap <= max(prev[3], ln.h, 1) * 2:
                out[-1] = (prev[0], min(prev[1], ln.y), max(prev[0] + prev[2], ln.x + ln.w) - prev[0], max(prev[3], ln.h), prev[4] + txt)
                continue
        out.append((ln.x, ln.y, ln.w, ln.h, txt))
    return out


def parse_wuwa_preview_poster(lines: list, teased: "list[str] | tuple[str, ...] | None" = None) -> "list[tuple[str, str]]":
    """从库街区官方「版本前瞻」长图 OCR 提取 [(新五星角色名, 卡池名)]（按第一/第二阶段顺序）。
    每阶段最左侧卡片为新角色首发池，其余为复刻池；有预告角标列表时优先精确/纠偏匹配并屏蔽立绘区装饰误识（如 二、/4刀）。
    """
    cards = _merge_card_lines(lines or [])
    y_new = next((y for _, y, _, _, t in cards if "全新角色" in t), None)
    if y_new is None:
        return []
    y_gacha = next((y for _, y, _, _, t in cards if y > y_new and ("唤取" in t or "喚取" in t) and ("预告" in t or "預告" in t or "活动" in t)), None)
    if y_gacha is None:
        return []
    y_p1 = next((y for _, y, _, _, t in cards if y > y_gacha and _WW_PREV_P1.search(t)), None)
    if y_p1 is None:
        return []
    y_p2 = next((y for _, y, _, _, t in cards if y > y_p1 and _WW_PREV_P2.search(t)), None)
    y_end = next((y for _, y, _, _, t in cards if y > (y_p2 or y_p1) and _WW_PREV_STOP.search(t)), 10**9)

    teased_clean = [_one_dot(str(x).strip()) for x in (teased or ()) if str(x or "").strip()]
    allow_one = any(len(t) == 1 for t in teased_clean)
    matched, fallback = [], []
    for _, _, _, _, raw in sorted((c for c in cards if y_new < c[1] < y_gacha), key=lambda c: (c[1] // 120, c[0])):
        nm = _clean_preview_label(raw, allow_one=allow_one)
        if not nm:
            continue
        if teased_clean:
            hit = next((t for t in teased_clean if t == nm), None) or next(
                (t for t in teased_clean if len(t) >= 2 and abs(len(t) - len(nm)) <= 1
                 and (_fuzzy_name_in(t, nm, 1) or _fuzzy_name_in(nm, t, 1))), None)
            if hit:
                if hit not in matched:
                    matched.append(hit)
                continue
        if len(nm) >= 2 and nm not in fallback:
            fallback.append(nm)
    new_chars = matched or fallback
    if not new_chars:
        return []

    def leftmost_pool(lo: int, hi: int) -> str:
        cands = [(x, y, lbl) for x, y, _, _, raw in cards if lo < y < hi
                 and (lbl := _clean_preview_label(raw)) and len(lbl) >= 3
                 and not (_WW_PREV_P1.search(lbl) or _WW_PREV_P2.search(lbl) or _WW_PREV_STOP.search(lbl))]
        return min(cands, key=lambda c: c[0])[2] if cands else ""

    out: list[tuple[str, str]] = []
    if p1 := leftmost_pool(y_p1, y_p2 if y_p2 is not None else y_end):
        out.append((new_chars[0], p1))
    if y_p2 is not None and len(new_chars) >= 2 and (p2 := leftmost_pool(y_p2, y_end)):
        out.append((new_chars[1], p2))
    return out


def wuwa_version_preview(events: list, detail_of, now: datetime, cur_ver: "tuple[int, int] | None" = None
                         ) -> "tuple[str, datetime, str, list[tuple[str, int, int]]] | None":
    """从库街区官方「版本前瞻」帖提取下一版本上线日期与配图：(版本号, 无时刻日期, 来源描述, 图片列表)。
    排除「前瞻通讯预告」（写的是直播时间而非更新日），且仅接受不早于今天、高于当前版本的日期。
    """
    rows = sorted(_kuro_rows(
        events,
        lambda at, title: at <= now and "预告" not in title and ("版本前瞻" in title or "版本内容前瞻" in title or "前瞻通讯" in title),
        "库街区版本前瞻列表里有 %d 条发布时间解析失败，已跳过",
    ), reverse=True)
    for at, pid, title in rows[:6]:
        detail = detail_of(pid) or {}
        if not (m := _WW_PREVIEW_DATE.search(title + " " + _kuro_text(detail))):
            continue
        ver = m.group(1)
        if cur_ver is not None and tuple(int(x) for x in ver.split(".", 1)) <= cur_ver:
            continue
        if (day := _safe_dt(at.year, int(m.group(2)), int(m.group(3)), what="版本前瞻上线日期")) is None:
            continue
        if (day - at).days < -180:
            if (day := _safe_dt(at.year + 1, day.month, day.day, what="版本前瞻跨年上线日期")) is None:
                continue
        if day.date() < now.date():
            continue
        imgs = [(str(c["url"]), int(c.get("imgWidth") or 0), int(c.get("imgHeight") or 0))
                for c in detail.get("postContent") or [] if c.get("contentType") == 2 and c.get("url")]
        return ver, day, f"{_KURO_POST_URL.format(id=pid)}「{title}」{at:%m-%d %H:%M} 发", imgs
    return None


def wuwa_news_post(events: list, ver: "str | None", now: datetime) -> "tuple[str, str, datetime] | None":
    """(post id, title, published) of the newest 「版本资讯」 post up to `now`,
    for version `ver` when known."""
    rows = _kuro_rows(events, lambda at, title: at <= now and "版本资讯" in title and (not ver or f"{ver}版本" in title),
                      "库街区版本资讯列表里有 %d 条发布时间解析失败，已跳过")
    if not rows:
        return None
    at, pid, title = max(rows, key=lambda r: r[0])
    return pid, title, at


def _rows(lines: list) -> "list[tuple[int, str]]":
    """OCR lines joined into rows (same baseline, left to right), top to bottom:
    an engine may split 「2026年10月22日10:00 ~ 2026年…」 at the spaces."""
    rows: "list[list]" = []
    for ln in sorted(lines, key=lambda x: (x.y, x.x)):
        if rows and abs(ln.y - rows[-1][0].y) <= max(rows[-1][0].h, 1) // 2:
            rows[-1].append(ln)
        else:
            rows.append([ln])
    return [(r[0].y, "".join(x.text for x in sorted(r, key=lambda x: x.x)).replace(" ", "")) for r in rows]


_WW_P2_GACHA_HDR = re.compile(r"第[二2](?:阶段|階段|期).{0,10}(?:角色|武器|活动).{0,10}唤取")
_WW_SHOP_ROW = re.compile(r"饰品|服饰|衣装|涂装|礼包|商城|限购|特惠")
_WW_CAL_OPEN_MD = re.compile(r"(?:20\d{2}[·./\-年])?0?(\d{1,2})[·./\-月]0?(\d{1,2})日?(?:后开放)?")


def _char_badge_match(char: str, txt: str) -> bool:
    """卡池卡片角色角标匹配：兼容『锁暝UP!』、OCR 近形字『清舀UP!R』及漏识 UP! 后的独立角标『．露希尔』，排除商城饰品行。"""
    if not char or _WW_SHOP_ROW.search(txt):
        return False
    up = txt.upper()
    if f"{char}U" in up:
        return True
    if len(char) >= 2:
        if "UP" in up and _fuzzy_name_in(char, up.split("UP", 1)[0], 1 if len(char) >= 3 else 0):
            return True
        cleaned = re.sub(r"^[^A-Za-z\u4e00-\u9fff]+|[^A-Za-z\u4e00-\u9fff]+$", "", txt)
        if cleaned == char:
            return True
    return False


def _poster_phase2_header_span(lines: list) -> "tuple[datetime, datetime] | None":
    """从长图『第二阶段角色/武器活动唤取』结构化标题下方直接提取第二期服务器起止时刻（零依赖卡池立绘艺术字 OCR）。"""
    rows = _rows(lines)
    for idx, (_y, txt) in enumerate(rows):
        if not _WW_P2_GACHA_HDR.search(txt):
            continue
        for k in range(idx + 1, min(idx + 4, len(rows))):
            if "服务器时间" not in rows[k][1]:
                continue
            m = _WW_POSTER_SPAN.search(rows[k][1]) or (_WW_POSTER_SPAN.search(rows[k - 1][1]) if k else None)
            if not m:
                continue
            try:
                g = [int(x) for x in m.groups()]
                return datetime(*g[:5]), datetime(*g[5:])
            except ValueError:
                continue
    return None


def _poster_overview_pool_dates(lines: list, pool: str) -> "set[tuple[int, int]]":
    """从版本资讯总览日历图（首张总览长图）提取池名对应卡列的开放月/日集合，如『沙与泪的晨曲』-> {(1, 14)}。"""
    want = pool.replace(" ", "")
    if not want:
        return set()
    miss = 2 if len(want) >= 6 else 1 if len(want) >= 4 else 0
    pool_boxes = [ln for ln in lines if _fuzzy_name_in(want, str(ln.text or "").replace(" ", ""), miss)]
    if not pool_boxes:
        return set()
    out: "set[tuple[int, int]]" = set()
    for pb in pool_boxes:
        col_tol = max(getattr(pb, "w", 0) or 200, 180)
        for ln in lines:
            if abs(getattr(ln, "x", 0) - getattr(pb, "x", 0)) > col_tol:
                continue
            t = str(ln.text or "").replace(" ", "")
            if ("后开放" in t or re.search(r"20\d{2}[·./\-]", t)) and (m := _WW_CAL_OPEN_MD.search(t)):
                mo, da = int(m.group(1)), int(m.group(2))
                if 1 <= mo <= 12 and 1 <= da <= 31:
                    out.add((mo, da))
    return out


def parse_wuwa_poster(lines: list, pool: str, char: str = "") -> "tuple[datetime, datetime] | None":
    """(start, end) of `pool` from a version-news poster."""
    want = pool.replace(" ", "")
    miss, rows = (2 if len(want) >= 6 else 1 if len(want) >= 4 else 0), _rows(lines)
    for i, (_y, txt) in enumerate(rows):
        if not (_fuzzy_name_in(want, txt, miss) or _char_badge_match(char, txt)):
            continue
        if (k := next((j for j in range(i - 1, -1, -1) if "服务器时间" in rows[j][1]), None)) is None:
            continue
        # an engine that puts 「（服务器时间）」 on a row of its own leaves the span
        # on the row above it
        if not (m := _WW_POSTER_SPAN.search(rows[k][1]) or (_WW_POSTER_SPAN.search(rows[k - 1][1]) if k else None)):
            continue
        g = [int(x) for x in m.groups()]
        try:
            return datetime(*g[:5]), datetime(*g[5:])
        except ValueError:
            # 某一行 OCR 误识别出非法日期时继续往后找，不直接提前放弃整张海报
            continue
    return None


_BILI_UID = 1955897084
_BILI_SPI = "https://api.bilibili.com/x/frontend/finger/spi"
_BILI_NAV = "https://api.bilibili.com/x/web-interface/nav"
_BILI_FEED = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"
_BILI_OPUS_FEED = "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/feed/space"
_BILI_DETAIL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
_BILI_POST_URL = "https://www.bilibili.com/opus/{id}"
_BILI_MIX = (46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
             33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
             61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
             36, 20, 34, 44, 52)
_BILI_PAGES = 12
_BILI_OLDEST = timedelta(days=50)
_BILI_TRIES = 5
_BILI_OPUS_TRIES = 3
# B 站翻页/退避的单次最大墙钟预算（秒），避免风控连睡数分钟卡死同步日报线程。
_BILI_BUDGET_S = 45.0


_BILI_SPACE_PARAMS = {
    "host_mid": _BILI_UID, "timezone_offset": -480, "platform": "web",
    "features": "itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote",
    "web_location": "333.1387", "dm_img_list": "[]",
    "dm_img_str": "V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wIENocm9taXVtKQ",
    "dm_cover_img_str": "QU5HTEUgKEdvb2dsZSwgVnVsa2FuIDEuMy4wIChTd2lmdFNoYWRlciBEZXZpY2UpKQ",
    "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}',
}


class BiliFeedProblem(RuntimeError):
    """The Bilibili space feed answered but listed nothing readable: a source
    problem (risk control, or a changed response shape), not "no post"."""


def bili_sign(params: dict, img_key: str, sub_key: str, wts: int) -> str:
    """The query string with `wts` and `w_rid` (WBI signature)."""
    import hashlib  # noqa: PLC0415
    mixin = "".join((img_key + sub_key)[i] for i in _BILI_MIX)[:32]
    q = urllib.parse.urlencode(sorted((a, "".join(c for c in str(b) if c not in "!'()*"))
                                      for a, b in dict(params, wts=wts).items()))
    return q + "&w_rid=" + hashlib.md5((q + mixin).encode()).hexdigest()


def bili_wbi_keys(nav: dict) -> "tuple[str, str]":
    """(img_key, sub_key) from an x/web-interface/nav answer: the file stems of
    wbi_img.img_url / sub_url. The answer is code -101 for a visitor and still
    carries them (2026-10-05)."""
    wbi = ((nav or {}).get("data") or {}).get("wbi_img") or {}
    keys = tuple(str(wbi.get(k) or "").rsplit("/", 1)[-1].split(".")[0] for k in ("img_url", "sub_url"))
    if not all(re.fullmatch(r"[0-9a-f]{32}", x) for x in keys):
        raise BiliFeedProblem(f"nav gave no WBI keys: {bili_shape(nav)}")
    return keys


def bili_shape(d) -> str:
    """The raw shape of a Bilibili answer for the log: the envelope and `data`
    verbatim except that the item list is counted, not printed."""
    if not isinstance(d, dict):
        return repr(d)[:300]
    out = dict(d)
    if isinstance(out.get("data"), dict):
        out["data"] = {k: (f"<{len(v)} items>" if k == "items" and isinstance(v, list) else v)
                       for k, v in out["data"].items()}
    return json.dumps(out, ensure_ascii=False)[:400]


def _bili_at(it: dict) -> "datetime | None":
    try:
        return datetime.fromtimestamp(int(((it.get("modules") or {}).get("module_author") or {}).get("pub_ts")),
                                      tz=SERVER_TZ).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _bili_text(it: dict) -> str:
    """All user-visible text of a Bilibili dynamic item (opus, archive, live_rcmd, desc)."""
    if not isinstance(md := (it.get("modules") or {}).get("module_dynamic"), dict):
        return ""
    major = md.get("major") if isinstance(md.get("major"), dict) else {}
    opus = major.get("opus") if isinstance(major.get("opus"), dict) else {}
    summary = opus.get("summary") if isinstance(opus.get("summary"), dict) else {}
    archive = major.get("archive") if isinstance(major.get("archive"), dict) else {}
    desc = md.get("desc") if isinstance(md.get("desc"), dict) else {}
    parts = [str(opus.get("title") or ""), str(summary.get("text") or ""),
             str(archive.get("title") or ""), str(archive.get("desc") or ""), str(desc.get("text") or "")]
    live = major.get("live_rcmd")
    if isinstance(live, str):
        try:
            live = json.loads(live)
        except ValueError:
            parts.append(live)
    if isinstance(live, dict):
        cands = [live]
        content = live.get("content")
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                parts.append(content)
        if isinstance(content, dict):
            cands.append(content)
        for d in cands:
            info = d.get("live_play_info")
            parts += [str(d.get("title") or ""), str(info.get("title") or "") if isinstance(info, dict) else ""]
    return "\n".join(p for p in parts if p)


def wuwa_bili_post(items: list, ver: "str | None", now: datetime
                   ) -> "tuple[str, str, list[tuple[str, int, int]]] | None":
    """(dynamic id, first line, [(image URL, width, height)]) of the newest
    「版本资讯」 dynamic up to `now`, for version `ver` when known."""
    best = None
    for it in items or []:
        op = (((it.get("modules") or {}).get("module_dynamic") or {}).get("major") or {}).get("opus") or {}
        head = next((x for x in str((op.get("summary") or {}).get("text") or "").splitlines() if "版本资讯" in x), "")
        if not head or (ver and f"{ver}版本" not in head) or (at := _bili_at(it)) is None:
            continue
        pics = [(str(p.get("url") or "").replace("http://", "https://", 1), int(p.get("width") or 0),
                 int(p.get("height") or 0)) for p in op.get("pics") or [] if p.get("url")]
        if at <= now and (best is None or at > best[0]):
            best = (at, str(it.get("id_str") or ""), head.strip(), pics)
    return best[1:] if best else None


def _bili_visitor_cookie(get) -> str:
    """Fetch visitor buvid3/buvid4 cookie from SPI; raise BiliFeedProblem on malformed answer."""
    raw = get(_BILI_SPI, "")
    spi = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else None
    if not spi or not spi.get("b_3") or not spi.get("b_4"):
        raise BiliFeedProblem(f"spi gave no buvid: {bili_shape(raw)}")
    return f"buvid3={spi['b_3']}; buvid4={urllib.parse.quote(str(spi['b_4']))}"


def _bili_opus_detail(opus_id: str, get, cookie: str) -> dict:
    """Fetch one Bilibili opus dynamic detail item (carrying pub_ts and full pics)."""
    d = get(f"{_BILI_DETAIL}?id={urllib.parse.quote(str(opus_id))}&features=itemOpusStyle", cookie)
    data = d.get("data") if isinstance(d, dict) and isinstance(d.get("data"), dict) else {}
    if not (isinstance(d, dict) and d.get("code") == 0 and isinstance(item := data.get("item"), dict)):
        raise BiliFeedProblem(f"opus detail {opus_id} unreadable: {bili_shape(d)}")
    return item


def _walk_bili_feed(kind: str, log_prefix: str, ver: "str | None", sleep, cookie: str,
                    cookie_src, tries: int, page_pause: int, retry_mult: int, fetch_page):
    """共享 B 站动态翻页骨架（总预算超时、重试自动刷新访客 Cookie、空列表风控判错与翻页终止）。"""
    import time as _time  # noqa: PLC0415
    deadline, offset = _time.monotonic() + _BILI_BUDGET_S, ""
    for page in range(_BILI_PAGES):
        if page:
            if _time.monotonic() >= deadline:
                raise BiliFeedProblem(f"{kind} timed out after {_BILI_BUDGET_S:.0f}s at page {page + 1}")
            sleep(page_pause)
        shapes = []
        for attempt in range(tries):
            if attempt:
                if _time.monotonic() >= deadline:
                    raise BiliFeedProblem(f"{kind} timed out after {_BILI_BUDGET_S:.0f}s at page {page + 1}")
                sleep(retry_mult * attempt)
                # 关键修复：每次重试都刷新一次 buvid3/buvid4 访客 Cookie，避免风控 Cookie 复用
                cookie = _bili_visitor_cookie(cookie_src)
            d = fetch_page(page, offset, cookie)
            data = d.get("data") if isinstance(d, dict) and isinstance(d.get("data"), dict) else {}
            if isinstance(d, dict) and d.get("code") == 0 and (items := data.get("items") or []):
                break
            shapes.append(bili_shape(d))
        else:
            raise BiliFeedProblem(f"{kind} page {page + 1} listed nothing in {tries} tries "
                                  f"(risk control, not \"no post\"): {shapes[-1]}")
        yield page, items, cookie
        if not data.get("has_more") or not (offset := str(data.get("offset") or "")):
            log.info("%s: no %s version-news post, the feed ends at page %d", log_prefix, ver or "current", page + 1)
            return
    log.info("%s: no %s version-news post in %d pages", log_prefix, ver or "current", _BILI_PAGES)


def _bili_opus_poster(ver: "str | None", now: datetime, get, sleep, cookie: str = "", cookie_get=None):
    """B 站版本资讯主路径：走免 WBI 签名的 opus/feed/space + dynamic detail。"""
    fetch_page = lambda page, offset, ck: get(f"{_BILI_OPUS_FEED}?{urllib.parse.urlencode({'host_mid': _BILI_UID, 'page': page + 1, 'type': 'all', 'offset': offset})}", ck)  # noqa: E731
    for page, items, ck in _walk_bili_feed("opus feed", "Bilibili opus feed", ver, sleep, cookie,
                                           cookie_get or get, _BILI_OPUS_TRIES, 1, 2, fetch_page):
        opus_ids = [str(it.get("opus_id") or "") for it in items if isinstance(it, dict) and it.get("opus_id")]
        if not opus_ids:
            raise BiliFeedProblem(f"opus feed page {page + 1}: none of {len(items)} items has opus_id "
                                  f"(shape changed?): {json.dumps(items[0], ensure_ascii=False)[:400]}")
        saw_preview = False
        for it in items:
            if not isinstance(it, dict):
                continue
            oid, text = str(it.get("opus_id") or ""), str(it.get("content") or "")
            saw_preview = saw_preview or bool(ver and f"{ver}版本前瞻" in text)
            head = next((x for x in text.splitlines() if "版本资讯" in x), "")
            if oid and head and (not ver or f"{ver}版本" in head) and (hit := wuwa_bili_post([_bili_opus_detail(oid, get, ck)], ver, now)):
                return _BILI_POST_URL.format(id=hit[0]), hit[1], hit[2]
        if saw_preview:
            log.info("Bilibili opus feed: no %s version-news post; page %d reached %s版本前瞻", ver, page + 1, ver)
            return None
        if page >= 2 and (newest_at := _bili_at(_bili_opus_detail(opus_ids[0], get, ck))) is not None and newest_at < now - _BILI_OLDEST:
            log.info("Bilibili opus feed: no %s version-news post; page %d's newest item is %s, past the cutoff",
                     ver or "current", page + 1, f"{newest_at:%Y-%m-%d}")
            return None
    return None


def _bili_space_feed(ver: "str | None", now: datetime, get, sleep, clock, cookie: str):
    """B 站版本资讯次兜底：旧 WBI 签名 feed/space 接口（仅在 opus/feed/space 主路径异常时启用）。"""
    img_key, sub_key = bili_wbi_keys(get(_BILI_NAV, cookie))   # once per run
    preview_at: datetime | None = None
    fetch_page = lambda _p, offset, ck: get(f"{_BILI_FEED}?{bili_sign({**_BILI_SPACE_PARAMS, 'offset': offset}, img_key, sub_key, int(clock()))}", ck)  # noqa: E731
    for page, items, _ck in _walk_bili_feed("space feed", "Bilibili feed", ver, sleep, cookie,
                                            get, _BILI_TRIES, 2, 3, fetch_page):
        if not (dated := [t for t in map(_bili_at, items) if t]):
            raise BiliFeedProblem(f"space feed page {page + 1}: none of {len(items)} items has "
                                  f"modules.module_author.pub_ts (shape changed?): {json.dumps(items[0], ensure_ascii=False)[:400]}")
        if hit := wuwa_bili_post(items, ver, now):
            return _BILI_POST_URL.format(id=hit[0]), hit[1], hit[2]
        if ver:
            for it in items:
                if (at := _bili_at(it)) and at <= now and f"{ver}版本前瞻" in _bili_text(it) and (preview_at is None or at > preview_at):
                    preview_at = at
            unpinned = dated[1:] if len(dated) > 1 and dated[0] < dated[1] else dated
            if preview_at is not None and min(unpinned) <= preview_at:
                log.info("Bilibili feed: no %s version-news post; page %d reached %s, past %s版本前瞻 (%s)",
                         ver, page + 1, f"{min(unpinned):%Y-%m-%d}", ver, f"{preview_at:%Y-%m-%d}")
                return None
        if max(dated) < now - _BILI_OLDEST:
            log.info("Bilibili feed: no %s version-news post; page %d's newest item is %s, past the cutoff",
                     ver or "current", page + 1, f"{max(dated):%Y-%m-%d}")
            return None
    return None


def _bili_poster(ver: "str | None", now: datetime, get=None, sleep=None, clock=None, opus_get=None):
    """鸣潮三门瀑布三门：获取 B 站版本资讯帖 (动态地址, 标题, 图片列表)；正常翻完没帖子返回 None。

    优先走实测稳定的 opus/feed/space 主路径（重试内刷新 buvid3/buvid4 Cookie）；
    仅当 opus 主路径触发风控或结构异常时，再自动退回旧 WBI 签名 feed/space 次兜底；
    两条路线都失败时抛出 BiliFeedProblem。
    """
    import time  # noqa: PLC0415
    hdr_base = {"Origin": "https://space.bilibili.com", "Referer": f"https://space.bilibili.com/{_BILI_UID}/dynamic"}
    get_fn = get or (lambda url, ck: hub._json(url, _UA_BROWSER, None, {"Cookie": ck, **hdr_base}))
    opus_fn, sleep, clock = (opus_get if opus_get is not None else get_fn), (sleep or hub._pause), (clock or time.time)
    # 先拉一次访客 buvid3/buvid4 Cookie；若首轮 SPI 异常，记下错误继续走 opus，失败后再按次兜底统一报错
    cookie, spi_err = "", None
    try:
        cookie = _bili_visitor_cookie(get_fn)
    except BiliFeedProblem as exc:
        spi_err = exc
    try:
        return _bili_opus_poster(ver, now, opus_fn, sleep, cookie=cookie, cookie_get=get_fn)
    except BiliFeedProblem as opus_err:
        log.info("Bilibili opus/feed/space 主路径触发风控或结构异常，切 WBI feed/space 次兜底重试：%s", opus_err)
        try:
            return _bili_space_feed(ver, now, get_fn, sleep, clock, cookie or _bili_visitor_cookie(get_fn))
        except BiliFeedProblem as space_err:
            raise BiliFeedProblem(f"{f'spi failed: {spi_err}; ' if spi_err else ''}{opus_err}; space fallback failed: {space_err}") from space_err


class KuroListProblem(RuntimeError):
    """The 库街区 official-news list answered without a list: a source problem,
    not "no post" (the same distinction as BiliFeedProblem)."""


class KuroAnswerProblem(RuntimeError):
    """库街区 answered HTTP 200 with an error code in the body: a failed fetch, not
    "nothing found"."""


_KURO_OK = 200


def kuro_checked(answer, what: str):
    """`answer` unchanged, or KuroAnswerProblem when its body carries a code other
    than 200. Without the check an error body (data null) read as an empty list or
    an empty post, i.e. "nothing found". A body with no `code` at all is left to
    the caller's shape checks, as before."""
    if isinstance(answer, dict) and "code" in answer and answer.get("code") != _KURO_OK:
        raise KuroAnswerProblem(f"库街区 {what} 返回 code={answer.get('code')!r}："
                                f"{json.dumps(answer, ensure_ascii=False)[:300]}")
    return answer


def _kuro_poster(ver: "str | None", now: datetime, get=None):
    """(page URL, title, images) of the 库街区 version-news post; None when the
    list reads fine but the post is not in it. Raises KuroListProblem when the
    answer carries no list."""
    get = get or _kuro_default
    # An error body has no list either: KuroListProblem below covers it.
    answer = get(_KURO_NEWS, {"gameId": 3, "eventType": 2, "pageSize": 200})
    events = ((answer if isinstance(answer, dict) else {}).get("data") or {}).get("list")
    if not isinstance(events, list):
        raise KuroListProblem(f"official-news list came back without a list: {json.dumps(answer, ensure_ascii=False)[:300]}")
    if not (hit := wuwa_news_post(events, ver, now)):
        log.info("库街区官方资讯里没找到 %s 版本资讯帖（列表 %d 条）", ver or "当期", len(events))
        return None
    pid, title, _at = hit
    imgs = [(str(c["url"]), int(c.get("imgWidth") or 0), int(c.get("imgHeight") or 0))
            for c in _kuro_detail(get, pid).get("postContent") or [] if c.get("contentType") == 2 and c.get("url")]
    return _KURO_POST_URL.format(id=pid), title, imgs


_WW_GACHA_SPAN = re.compile(r"活动时间[✦\s：:]*(?:(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：](\d{2})|(\d+\.\d+)版本更新后)"
                            r"\s*[~～\-—至]+\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：](\d{2})")
_WW_GACHA_CHECKED = "2.6–3.6 九期第一期结束 09:59、第二期同日 10:00 开，9 期全中"


def _kuro_text(detail: dict) -> str:
    return hub._html_plain_text(" ".join(
        str(c.get("content") or "") for c in detail.get("postContent") or [] if c.get("contentType") != 2))


def wuwa_gacha_notice(events: list, detail_of, ver: "str | None", pool: str, now: datetime
                      ) -> "tuple[str, datetime, datetime | None, str] | None":
    """`pool`'s start from the 库街区 banner notices: ("公告原文", start, end, where)
    once its own notice is out, else ("推导", first half's end + 1 min, None, where)
    from the version's first-half notice, else None. `detail_of(post id)` is the
    getPostDetail postDetail."""
    rows = sorted(_kuro_rows(events, lambda at, title: at <= now and "唤取" in title,
                             "库街区唤取公告列表里有 %d 条发布时间解析失败，已跳过"), reverse=True)
    tag = f"【{ver}版本】" if ver else ""
    own = [r for r in rows if f"[{pool}]" in r[2] or (tag and tag in r[2] and ("第二期" in r[2] or "第二阶段" in r[2]))]
    for at, pid, title in own[:3]:
        text = _kuro_text(detail_of(pid))
        if (f"「{pool}」" not in text and f"[{pool}]" not in title) or not (m := _WW_GACHA_SPAN.search(text)) or not m.group(1):
            continue
        start = _safe_dt(*map(int, m.groups()[:5]), what="唤取公告开始时间")
        end = _safe_dt(*map(int, m.groups()[6:]), what="唤取公告结束时间")
        if start is not None and end is not None:
            return "公告原文", start, end, f"{_KURO_POST_URL.format(id=pid)}「{title}」{at:%m-%d %H:%M} 发"
    for at, pid, title in [r for r in rows if tag and tag in r[2] and ("第一期" in r[2] or "第一阶段" in r[2])][:1]:
        if (m := _WW_GACHA_SPAN.search(_kuro_text(detail_of(pid)))) and (end1 := _safe_dt(*map(int, m.groups()[6:]), what="第一期唤取结束时间")) is not None:
            return ("推导", end1 + timedelta(minutes=1), None,
                    f"{_KURO_POST_URL.format(id=pid)}「{title}」{at:%m-%d %H:%M} 发，第一期 {end1:%m-%d %H:%M} 结束")
    return None


def _kuro_gacha(ver: "str | None", pool: str, now: datetime, get=None):
    get = get or _kuro_default
    events = (kuro_checked(get(_KURO_NEWS, {"gameId": 3, "eventType": 3, "pageSize": 100}), "唤取公告列表").get("data") or {}).get("list")
    return wuwa_gacha_notice(events or [], lambda pid: _kuro_detail(get, pid), ver, pool, now)


_AGENT_DOWN = object()
_DOOR_ERR_MAP = (
    (ForbiddenOverseasError, "境外地址已拦截"),
    ((KuroListProblem, KuroAnswerProblem), "官方返回格式不对"),
    (BiliFeedProblem, "动态列表暂时读不到"),
    (TimeoutError, "连接超时"),
    (OSError, "网络请求失败"),
)


def _door_err_zh(exc: BaseException) -> str:
    """把版本资讯源异常转为纯中文白话原因，绝不把英文异常类名写进群告警。"""
    return next((msg for cls, msg in _DOOR_ERR_MAP if isinstance(exc, cls)), "读取失败")


def _poster_read(what: str, zh: str, page: str, title: str, imgs: list, read_image, tr: "Trace",
                 failed: "list[str] | None", extract, *, warn_down: bool = True):
    """Read the long images of one copy of the post; the extracted value, None, or
    _AGENT_DOWN when the OCR agent failed (each strip may wait up to 90 s, so
    nothing else is tried this run). An image that could not be read is
    appended to `failed`, in words."""
    for n, (url, w, h) in enumerate(imgs, 1):
        # only the long posters; the cover and the small cards carry no schedule
        if h <= 1.8 * max(w, 1):
            continue
        try:
            lines = read_image(url)
        except Exception as e:
            log.debug("%s版本资讯第 %d 张图读图失败详情：%s: %s", what, n, type(e).__name__, e)
            log.info("%s版本资讯第 %d 张图读图失败", what, n, exc_info=True)
            if failed is not None:
                failed.append(f"{zh}那一帖第 {n} 张图没读下来（{_door_err_zh(e)}）")
            continue
        if lines is None:
            if warn_down:
                log.warning("%s版本资讯第 %d 张图没读出来，这次不再读后面的图", zh, n)
            if failed is not None:
                failed.append(f"{zh}那一帖第 {n} 张图没读出来（读图没有结果）")
            return _AGENT_DOWN
        if hit := extract(lines):
            val, detail = hit
            tr.src("鸣潮", "版本资讯", f"{what} {page}「{title}」第 {n} 张图 {url}", detail)
            return val
    return None


def _door(tr: "Trace", what: str, outcome: str) -> None:
    """One door's outcome in the trace, 「鸣潮｜版本资讯门｜<door>｜…」: the machine
    checks #3 (the Bilibili door) and #58 (the 库街区 door) read it."""
    tr.src("鸣潮", "版本资讯门", what, outcome[:300])


_SITE_UNSET = object()


def _iter_poster_doors(ver: "str | None", now: datetime, tr: "Trace", get, bili, site,
                       failed: "list[str]", misses: "list[str] | None" = None,
                       err_tpl: str = "{zh}取不到（{err}）"):
    """遍历鸣潮三门瀑布（库街区 → 鸣潮官网 → B 站），统一异常日志/trace 记录并产出命中帖。"""
    doors = [("库街区", lambda: hub._kuro_poster(ver, now, get))]
    if site is not False and (site is not _SITE_UNSET or (get is None and bili is None) or getattr(hub, "_site_poster", _site_poster) is not _site_poster):
        site_arg = None if site is _SITE_UNSET else site
        doors.append(("鸣潮官网", lambda: hub._site_poster(ver, now, site_arg)))
    doors.append(("B 站", lambda: hub._bili_poster(ver, now, bili)))
    for what, find in doors:
        zh = "哔哩哔哩" if what == "B 站" else what
        try:
            found = find()
        except Exception as e:
            # 保留原始返回形状（如 BiliFeedProblem）记入 trace 与 debug，对外群告警严格纯中文
            log.debug("%s版本资讯帖取不到详情：%s: %s", what, type(e).__name__, e)
            log.info("%s版本资讯帖取不到", what, exc_info=True)
            tr.problems.append(f"鸣潮｜版本资讯｜{what}｜{type(e).__name__}: {e}")
            msg = err_tpl.format(zh=zh, err=_door_err_zh(e))
            failed.append(msg)
            if misses is not None:
                misses.append(msg)
            _door(tr, what, f"取不到：{type(e).__name__}: {e}")
            continue
        if not found:
            if misses is not None:
                misses.append(f"{zh}没有这一帖")
            _door(tr, what, "没有这一帖")
            continue
        yield what, zh, found


def _wuwa_poster_span(ver: "str | None", pool: str, char: str, now: datetime,
                      read_image, tr: "Trace", get=None, bili=None, site=_SITE_UNSET
                      ) -> "tuple[datetime, datetime] | None":
    """鸣潮三门瀑布取第二期卡池精确起止时刻：任一门成功即停，全门无结果时打纯中文 WARNING 进群。"""
    if not read_image:
        return None
    misses, failed = [], []
    for what, zh, (page, title, imgs) in _iter_poster_doors(ver, now, tr, get, bili, site, failed, misses):
        had = len(failed)
        seen_open_mds: "set[tuple[int, int]]" = set()

        def _extract_with_overview(lines, _mds=seen_open_mds):
            if span := parse_wuwa_poster(lines, pool, char):
                if span[1] > now:
                    return (span, f"{pool} {span[0]:%Y-%m-%d %H:%M}~{span[1]:%Y-%m-%d %H:%M}（服务器时间）")
            _mds |= _poster_overview_pool_dates(lines, pool)
            if _mds and (p2 := _poster_phase2_header_span(lines)) and p2[1] > now and (p2[0].month, p2[0].day) in _mds:
                return (p2, f"{pool} {p2[0]:%Y-%m-%d %H:%M}~{p2[1]:%Y-%m-%d %H:%M}（总览图日历+第二阶段结构化时刻）")
            return None

        span = _poster_read(what, zh, page, title, imgs, read_image, tr, failed, _extract_with_overview)
        mine = "；".join(failed[had:])
        if span is _AGENT_DOWN:
            _door(tr, what, f"长图没读出来：{mine}")
            return None       # _poster_read 已报警：桌面读屏助手本身不可用
        if span:
            tr.starts |= _stamps(span[0])
            tr.ends |= _stamps(span[1])
            _door(tr, what, f"给出了「{pool}」的唤取时间 {span[0]:%m-%d %H:%M}～{span[1]:%m-%d %H:%M}" + (f"（{mine}）" if mine else ""))
            if failed:
                # 部分版本资讯数据源出错靠另一源补到：属于真实异常，直推企微群，绝不压出群或进日报。
                log.warning("鸣潮 %s 版本资讯帖有 %d 处没取到，%s那一帖给出了「%s」的唤取时间\n%s",
                            ver or "当期", len(failed), zh, pool, "；".join(failed))
            return span
        log.info("%s %s 的长图里没读到「%s」的唤取时间", what, page, pool)
        misses.append(f"{zh}那一帖的长图里没读到「{pool}」")
        _door(tr, what, f"长图里没读到「{pool}」" + (f"（{mine}）" if mine else ""))
    log.warning("鸣潮 %s 版本资讯帖里没拿到「%s」的唤取时间（%s）：第二期卡池几点开，这次读不到长图上的官方时刻",
                ver or "当期", pool, "；".join(misses))
    return None


def image_reader(state_dir):
    """OCR for an official image: Windows.Media.Ocr through the desktop agent
    (desktop.py), cached per URL so the daily report does not spawn it again.
    None off Windows, where there is no agent."""
    import hashlib  # noqa: PLC0415

    from ark_relay.core import config, desktop  # noqa: PLC0415
    from ark_relay.core.config import atomic_write_bytes, atomic_write_text  # noqa: PLC0415
    if not config.IS_WINDOWS:
        return None
    d = Path(state_dir) / "desktop"
    cache_f = d / "image-ocr.json"

    def read(url: str) -> "list | None":
        cache, can_write_cache = _load_json_cache(cache_f, "官方海报读图", "官方海报读图本地记录内容损坏且无法隔离，本次不覆写原文件")
        key = f"{url}#2x"
        if key not in cache:
            req = urllib.request.Request(url, headers={"User-Agent": _UA_BROWSER})
            # 鸣潮长图下载统一走国内域名防跳转护栏，阻断首跳或 3xx 重定向连往境外站点
            with open_domestic_url(req, timeout=60) as r:
                raw = r.read()
            stem = f"img-{hashlib.sha1(url.encode()).hexdigest()[:10]}"
            d.mkdir(parents=True, exist_ok=True)

            def ocr_file(p: Path, data: bytes) -> "list | None":
                atomic_write_bytes(p, data)
                try:
                    return desktop.Desktop(state_dir).read_file(p)
                finally:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
            try:
                got = ocr_strips(raw, lambda png, i: ocr_file(d / f"{stem}-{i}.png", png))
            except Exception:
                log.warning("官方图转 PNG 失败，原样交给系统 OCR", exc_info=True)
                got = ocr_file(d / f"{stem}.webp", raw)
            # 读出空列表 [] 绝不永久写进缓存，避免一次性空白帧或识别异常永久毒化该海报 URL
            if not got:
                return got
            cache[key] = [vars(x) for x in got]
            if can_write_cache:
                atomic_write_text(cache_f, json.dumps(cache, ensure_ascii=False))
        return [desktop.Line(**o) for o in cache[key]]
    return read


_STRIP = 1400
_STRIP_OVERLAP = 200
_STRIP_MAX = 2000
_STRIP_MIN_WIDTH = 1000
# A not-tall image is enlarged only while its enlarged side stays below this.
_ONE_STRIP_MAX = 8000


def strip_plan(w: int, h: int) -> "tuple[float, list[tuple[int, int]]]":
    """(scale, [(top, height)] in source pixels). Anything not much taller than
    wide is one strip, enlarged two times while it stays under _ONE_STRIP_MAX px
    a side: Windows OCR misread the calendar's dates at its own size and read them
    right at two times (2026-10-06, mc #2)."""
    if h <= 2.5 * w:
        return (2.0 if max(w, h) * 2 <= _ONE_STRIP_MAX else 1.0), [(0, h)]
    scale = min(2.0, _STRIP_MIN_WIDTH / w) if w < _STRIP_MIN_WIDTH else min(1.0, _STRIP_MAX / w)
    size = min(_STRIP, int(_STRIP_MAX / scale))
    tops, top = [], 0
    while True:
        tops.append((top, min(size, h - top)))
        if top + size >= h:
            return scale, tops
        top += size - _STRIP_OVERLAP


def ocr_strips(raw: bytes, ocr_png) -> "list | None":
    """OCR `raw` (any format PIL reads) strip by strip; `ocr_png(png_bytes, i)` reads
    one strip. Lines come back in source-image coordinates; a line near an inner
    edge is taken from the strip where it sits away from the edge, so the overlap
    does not double it. None when any strip could not be read (nothing half-read
    gets cached)."""
    from io import BytesIO  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    from ark_relay.core.desktop import Line  # noqa: PLC0415
    im = Image.open(BytesIO(raw)).convert("RGB")
    scale, plan = strip_plan(*im.size)
    out = []
    for i, (top, h) in enumerate(plan):
        part = im.crop((0, top, im.size[0], top + h))
        if scale != 1.0:
            part = part.resize((round(part.size[0] * scale), round(h * scale)), Image.LANCZOS)
        buf = BytesIO()
        part.save(buf, format="PNG")
        if (got := ocr_png(buf.getvalue(), i)) is None:
            return None
        lo, hi = (_STRIP_OVERLAP // 2 if i > 0 else 0), (h - _STRIP_OVERLAP // 2 if i < len(plan) - 1 else h)
        out += [Line(ln.text, round(ln.x / scale), top + y, round(ln.w / scale), round(ln.h / scale))
                for ln in got if lo <= (y := round(ln.y / scale)) < hi]
    return out


_WW_FIRST_END = re.compile(r"版本更新后[~～\-—一至、]*(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2})[:：](\d{2})")


def parse_wuwa_poster_first_end(lines: list) -> "datetime | None":
    """The first half's end off a version-news poster."""
    rows = _rows(lines)
    for i, (_y, txt) in enumerate(rows):
        if (m := _WW_FIRST_END.search(txt)) and any("唤取" in r[1] for r in rows[max(0, i - 3):i]):
            try:
                return datetime(*map(int, m.groups()))
            except ValueError:
                continue
    return None


def wuwa_first_half_notice_end(events: list, detail_of, ver: str, now: datetime
                               ) -> "tuple[datetime, str] | None":
    """(end, where) of version `ver`'s first half from its Kuro BBS banner notice."""
    rows = _kuro_rows(events, lambda at, title: at <= now and f"【{ver}版本】" in title and ("第一期" in title or "第一阶段" in title) and "唤取" in title,
                      "库街区第一期唤取公告列表里有 %d 条发布时间解析失败，已跳过")
    for at, pid, title in sorted(rows, reverse=True)[:1]:
        if (m := _WW_GACHA_SPAN.search(_kuro_text(detail_of(pid)))) and (end := _safe_dt(*map(int, m.groups()[6:]), what="第一期唤取结束时间")) is not None:
            return end, f"{_KURO_POST_URL.format(id=pid)}「{title}」{at:%m-%d %H:%M} 发"
    return None


def _kuro_default(path: str, payload: dict) -> dict:
    return hub._json(_KURO + path, _UA_BROWSER, urllib.parse.urlencode(payload).encode(),
                     dict(_KURO_BBS_HDR, **{"Content-Type": "application/x-www-form-urlencoded"}))


def _kuro_detail(get, pid: str) -> dict:
    """getPostDetail's postDetail of post `pid` through `get(path, payload)`."""
    return ((kuro_checked(get(_KURO_POST, {"isOnlyPublisher": 0, "postId": pid, "showOrderType": 2}),
                          f"帖子 {pid}").get("data") or {}).get("postDetail") or {})


_DOTS = str.maketrans({"\u30fb": "\u00b7", "\uff65": "\u00b7", "\u2022": "\u00b7", "\u2027": "\u00b7"})


def _one_dot(name: str) -> str:
    return name.translate(_DOTS)


def wuwa_tabs(home: dict) -> "tuple[list[tuple[str, str, datetime, datetime]], list[str], int]":
    """The homepage's character-banner tabs: ([(banner name, the character's entry
    id or "", start, end)], the tabs whose dateRange cannot be read, how many tabs)."""
    out, bad, n_tabs = [], [], 0
    for m in (((home or {}).get("data") or {}).get("contentJson") or {}).get("sideModules") or []:
        title = str(m.get("title") or "")
        if "唤取" not in title or "角色" not in title:
            continue
        for tab in (m.get("content") or {}).get("tabs") or []:
            n_tabs += 1
            dr = (tab.get("countDown") or {}).get("dateRange") or []
            try:
                if len(dr) != 2:
                    raise ValueError(f"dateRange 是 {dr!r}")
                a, b = datetime.strptime(f"{dr[0]}:00", "%Y-%m-%d %H:%M:%S"), datetime.strptime(f"{dr[1]}:59", "%Y-%m-%d %H:%M:%S")
            except (ValueError, TypeError) as e:
                bad.append(f"「{str(tab.get('name') or '').strip()}」（{type(e).__name__}: {e}）")
                continue
            eid = ((imgs[0].get("linkConfig") or {}).get("entryId") if (imgs := tab.get("imgs") or []) else None)
            out.append((str(tab.get("name") or "").strip(), str(eid) if eid else "", a, b))
    return out, bad, n_tabs


def parse_wuwa(home: dict, name_of) -> list[Banner]:
    """Raises ValueError when there are character tabs but none has a readable
    dateRange (an empty return would read as "none", see _wuwa); some tabs
    unreadable is one WARNING. A tab whose character has no name is left out
    (_wuwa names it from the official notices when it can)."""
    tabs, bad, n_tabs = wuwa_tabs(home)
    out = [Banner("鸣潮", name, (who,), a, b) for name, eid, a, b in tabs
           if (who := _one_dot((name_of(eid) if eid else "").strip()))]
    if bad and len(bad) == n_tabs:
        raise ValueError(f"库街区 {n_tabs} 个角色唤取都读不出起止时间（countDown.dateRange）：" + "；".join(bad))
    if bad:
        log.warning("鸣潮：库街区 %d 个角色唤取里有 %d 个读不出起止时间，这几个池子这次没报\n%s", n_tabs, len(bad), "；".join(bad))
    return sorted(out, key=lambda x: x.end)


def wuwa_teased(records: list, now: datetime) -> list[str]:
    """Characters the Kuro wiki marks as previewed (announced, not yet released)."""
    out, bad_ts = [], 0
    for r in records or []:
        c = r.get("content") or {}
        if not c.get("showTeaserIcon") or str(c.get("showTeaserIconNum")) != "2":
            continue
        rng = c.get("teaserDateRange") or []
        try:
            a, b = (datetime.strptime(str(rng[k])[:19], "%Y-%m-%d %H:%M:%S") for k in (0, 1))
        except (ValueError, TypeError, IndexError):
            bad_ts += 1
            continue
        if (name := _one_dot(str(r.get("name") or "").strip())) and a <= now <= b:
            out.append(name)
    if bad_ts:
        log.info("库街区预告角色里有 %d 条预告时间解析失败，已跳过", bad_ts)
    return out


# The 「全新角色」 section in the body of the official bulletin has a fixed format:
#     5星共鸣者「景燃」（热熔 | 长刃）
#     ...
#     ※可通过[身赴三途]角色活动唤取获得。
_WW_ROLE = re.compile(r"5星共鸣者[「\[]([^」\]]+)[」\]]")
# 活动 is the usual word; collaboration and memory banners say 联动 / 忆旅 instead
# (the 库街区 notice titles of the 怒 烬中重燃 and 忆旅回响 banners), the same three
# words wuwa_history._WW_HIST_TITLE accepts.
_WW_POOL = re.compile(r"可通过[\[「]([^\]」]+)[\]」]角色(?:活动|联动|忆旅)唤取")


def parse_wuwa_preview(content: str) -> "list[tuple[str, str]]":
    """Extract (character, banner name) from the version bulletin body.

    Only the 「全新角色」 section is sliced out, and reruns are not in it.
    """
    text = hub._html_plain_text(content or "", sep="")
    if (i := text.find("全新角色")) < 0:
        return []
    seg = text[i:j if (j := text.find("全新武器", i)) > 0 else len(text)]
    hits = list(_WW_ROLE.finditer(seg))
    return [(_one_dot(m.group(1)), pool.group(1) if (pool := _WW_POOL.search(seg[m.end():hits[k + 1].start() if k + 1 < len(hits) else len(seg)])) else "")
            for k, m in enumerate(hits)]


_WW_NOTICE = ("https://aki-gm-resources-back.aki-game.com/gamenotice/G152/"
              "76402e5b20be2c39f095a152090afddc/zh-Hans.json")
# The character catalogue on the wiki (its id, read off the homepage's index tab).
_WW_CHAR_CATALOGUE = 1105
_WW_HDR = {"wiki_type": "9", "source": "h5", "referer": "https://wiki.kurobbs.com/"}
_WW_NOTICE_UP = re.compile(r"5星角色「([^」]+)」")
_WW_NOTICE_SPAN = re.compile(r"活动时间[✦\s]*(?:(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2})|(\d+\.\d+版本更新后))"
                             r"\s*[~～-]\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})")
_WW_NOTICE_TITLE = re.compile(r"[\[「]([^\]」]+)[\]」]\s*角色(?:活动|联动|忆旅)唤取")


def parse_wuwa_notice_banners(notice: dict) -> list[Banner]:
    """The in-game notice's own banner posts (`recommend[]`, 「[X]角色活动唤取」):
    the second official source for the running 鸣潮 banners.
    """
    out: list[Banner] = []
    for n in (notice or {}).get("recommend") or []:
        if not (tm := _WW_NOTICE_TITLE.search(str(n.get("tabTitle") or n.get("title") or "").replace("\n", " "))):
            continue
        txt = hub._html_plain_text(str(n.get("content") or ""))
        if not ((up := _WW_NOTICE_UP.search(txt)) and (sp := _WW_NOTICE_SPAN.search(txt))):
            continue
        g = sp.groups()
        start = _safe_dt(*map(int, g[:5]), what="游戏公告卡池开始时间") if g[0] else None
        end = _safe_dt(*map(int, g[6:]), 59, what="游戏公告卡池结束时间")
        if end is not None and (not g[0] or start is not None):
            out.append(Banner("鸣潮", tm.group(1).strip(), (_one_dot(up.group(1).strip()),), start, end, g[5] or ""))
    return out


_WW_CAL_TITLE = re.compile(r"(\d+\.\d+)版本活动日历")
_WW_CAL_IMG = re.compile(r"""src=["']([^"']+)["']""")
_WW_CAL_FIX = str.maketrans({
    "．": ".", "。": ".", "·": ".", "˙": ".",
    "]": "1", "］": "1", "I": "1", "l": "1", "|": "1", "丨": "1",
    "O": "0", "o": "0", "Ｏ": "0", "０": "0", "〇": "0",
    "一": "~", "—": "~", "–": "~", "～": "~", "〜": "~", "、": "~", "至": "~",
})
# A label start: 「DD.DD」 followed by a range separator (the text is normalised first).
# A single date with no separator is never a start on its own: it is as likely the
# END of the previous banner's range (「9.30~10.22」 vs 「10.22~11.11」 both leave a
# bare 10.22) as the start of this one, so only the range form is trusted.
_WW_CAL_SPAN = re.compile(r"(\d{1,2})[.](\d{1,2})[~\-]")


def wuwa_calendar_image(notice: dict) -> "tuple[str, str, str] | None":
    """(version, notice id, image URL) of the newest 「X版本活动日历」 post."""
    best = None
    for n in (notice or {}).get("activity") or []:
        if (m := _WW_CAL_TITLE.search(str(n.get("tabTitle") or ""))) and (img := _WW_CAL_IMG.search(str(n.get("content") or ""))):
            key = int(n.get("startTimeMs") or 0)
            if best is None or key > best[0]:
                best = (key, m.group(1), str(n.get("id") or ""), html.unescape(img.group(1)))
    return best[1:] if best else None


def parse_wuwa_calendar(lines: list, pool: str, now: datetime) -> "datetime | None":
    """The start date on the calendar label just above `pool`'s card."""
    want = pool.replace(" ", "")
    miss = 2 if len(want) >= 6 else 1 if len(want) >= 4 else 0
    for nm in lines:
        if not _fuzzy_name_in(want, nm.text.replace(" ", ""), miss):
            continue
        h, best = max(nm.h, 1), None
        for ln in lines:
            if not 0 < (dy := nm.y - ln.y) <= 3 * h:
                continue
            t = ln.text.replace(" ", "").translate(_WW_CAL_FIX)
            spans = list(_WW_CAL_SPAN.finditer(t))
            for i, m in enumerate(spans):
                x = (ln.x if i == 0 else ln.x + ln.w - int((len(t) - m.start()) * ln.h * 0.45) if i == len(spans) - 1
                     else ln.x + ln.w * m.start() // max(len(t), 1))
                if abs(x - nm.x) <= 3 * h and (best is None or dy < best[0]):
                    best = (dy, int(m.group(1)), int(m.group(2)))
        if best:
            try:
                day = datetime(now.year, best[1], best[2])
            except ValueError:
                continue
            # a calendar read in December can show January
            return day.replace(year=now.year + 1) if (now - day).days > 180 else day
    return None


def _wuwa_calendar_start(notice: dict, pool: str, now: datetime, end: datetime,
                         read_image, notes: "dict[str, str] | None", tr: "Trace"
                         ) -> "datetime | None":
    """`pool`'s start date from the version calendar image, or None (and a note
    saying where the date is, so the line does not claim it was never published).
    """
    if not (cal := hub.wuwa_calendar_image(notice)):
        return None
    ver, nid, url = cal
    where = f"{_WW_NOTICE} activity id={nid}「{ver}版本活动日历」{url}"
    if notes is None:
        tr.src("鸣潮", "版本日历", where, f"{pool} 没读图：另一来源已给出开启时刻（图上只有日期，没有几点）")
        return None
    day, got = None, ("这台机器不读图" if not read_image else "")
    try:
        lines = read_image(url) if read_image else None
        day = parse_wuwa_calendar(lines or [], pool, now) if lines else None
        if lines and not day:
            log.warning("鸣潮 %s 版本活动日历读了 %d 行，没找到「%s」的日期：%s", ver, len(lines), pool,
                        " / ".join(x.text for x in lines[:60]))
            got = f"读出 {len(lines)} 行，没找到它上方的日期：" + " / ".join(x.text for x in lines[:12])
        elif read_image and not lines:
            got = "读图没有结果：桌面读屏没返回" if lines is None else "图上一行字都没读出"
    except Exception as e:
        log.warning("鸣潮版本活动日历读图失败", exc_info=True)
        got = f"读图出错：{type(e).__name__}: {e}"
    if day is None or day.date() < now.date():
        if day is not None:
            got = f"读出的日期 {day:%m-%d} 已经过了"
        log.warning("这条公告只有图，没读到字：%s", where)
        tr.src("鸣潮", "版本日历", where, f"{pool} 的日期没读出（{got[:240]}）")
        # 读图失败已通过 log.warning 直推企微群；日报仅留中性提示，绝不写入「未能读取」
        notes["鸣潮"] = "时间见官方活动日历"
        return None
    tr.starts |= _stamps(day)
    notes["鸣潮"] = f"官方 {ver} 版本活动日历"
    tr.src("鸣潮", "版本日历", where, f"{pool} {day:%Y-%m-%d} 开（图上只有日期，没有几点）")
    tr.checks.append(f"鸣潮：版本日历 {pool} {day:%m-%d} 开 ↔ 当期 {end:%m-%d %H:%M} 结束 " + ("✓" if day.date() == end.date() else "✗"))
    return day


def _wuwa_second_half(notice: dict, p: str, w: str, now: datetime, end: "datetime | None",
                      read_image, notes: "dict[str, str] | None", tr: "Trace", kuro_get, bili_get,
                      site=_SITE_UNSET, cur_ver: "str | None" = None
                      ) -> "datetime | None":
    """The second half's start (banner `p`, character `w`) when the game notice gives none."""
    # In order: the banner's own Kuro BBS notice (text, to the minute); the
    # version-news poster (OCR, to the minute); the first half's printed
    # end + 1 min (worked out, said so on the line); the version calendar
    # (date only). Each clock time names where it came from in the trace.
    cal = hub.wuwa_calendar_image(notice)
    ver, gacha, gacha_why = ((cal[0] if cal else None) or cur_ver), None, ""
    try:
        gacha = _kuro_gacha(ver, p, now, kuro_get)
    except Exception as e:  # decided below, once the poster is read
        gacha_why = f"{type(e).__name__}: {e}"
        log.info("库街区唤取公告取不到", exc_info=True)
    if gacha and gacha[0] == "公告原文":
        _how, at, until, where = gacha
        tr.starts |= _stamps(at)
        tr.ends |= _stamps(until)
        tr.until["鸣潮"] = until
        tr.src("鸣潮", "唤取公告", where, f"{p} {at:%Y-%m-%d %H:%M}~{until:%Y-%m-%d %H:%M}（公告原文，服务器时间）")
        return at
    span = _wuwa_poster_span(ver, p, w, now, read_image, tr, kuro_get, bili_get, site=site)
    if gacha_why:
        # 库街区唤取公告拉取失败属于真实接口异常：即使长图兜底拿到时间，仍必须直推企微群暴露根因。
        if span:
            log.warning("库街区唤取公告没取到，版本资讯帖的长图给出了「%s」的开始时间\n唤取公告：%s", p, gacha_why)
        else:
            log.warning("库街区唤取公告取不到（%s），版本资讯帖的长图也没给出「%s」的开始时间", gacha_why, p)
    if gacha:
        _how, derived, _none, where = gacha
        tr.src("鸣潮", "唤取公告", where, f"{p} 推导 {derived:%Y-%m-%d %H:%M} 开（第一期结束 +1 分钟；{_WW_GACHA_CHECKED}）")
    at = None
    if span:
        at, tr.until["鸣潮"] = span
        if gacha:
            tr.checks.append(f"鸣潮：长图识别 {p} {at:%m-%d %H:%M} 开 ↔ 推导 {derived:%m-%d %H:%M} " + ("✓" if derived == at else "✗"))
    elif gacha:
        at = derived
        tr.starts |= _stamps(at)
        tr.how["鸣潮"] = f"第一期 {at - _SWAP:%H:%M} 结束后接着开，公告未出"
    day = hub._wuwa_calendar_start(notice, p, now, end, read_image, None if at else notes, tr)
    if at is not None:
        agree = "没读出 —" if day is None else f"{day:%m-%d} " + ("✓" if day.date() == at.date() else "✗")
        tr.checks.append(f"鸣潮：{'长图识别' if span else '推导'} {p} {at:%m-%d %H:%M} 开 ↔ 版本日历 {agree}")
        return at
    return day


def _wuwa_first_half_end(ver: str, now: datetime, read_image, tr: "Trace", kuro_get, bili_get,
                         site=_SITE_UNSET
                         ) -> "datetime | None":
    """获取下一版本第一期卡池结束时刻：先查库街区唤取公告，没有再走三门版本资讯长图
    （库街区 → 鸣潮官网 ArticleMenu.json → B 站 opus 主路径+WBI 兜底）。"""
    get, failed, hit = kuro_get or _kuro_default, [], None
    try:
        events = (kuro_checked(get(_KURO_NEWS, {"gameId": 3, "eventType": 3, "pageSize": 100}), "唤取公告列表").get("data") or {}).get("list")
        hit = wuwa_first_half_notice_end(events or [], lambda pid: _kuro_detail(get, pid), ver, now)
    except Exception as e:
        log.debug("库街区唤取公告取不到详情：%s: %s", type(e).__name__, e)
        log.info("库街区唤取公告取不到，下一版第一期的结束时刻改看长图", exc_info=True)
        failed.append(f"库街区唤取公告取不到（{_door_err_zh(e)}）")
    if hit:
        tr.src("鸣潮", "唤取公告", hit[1], f"{ver} 第一期 {hit[0]:%Y-%m-%d %H:%M} 结束（公告原文）")
        return hit[0]
    end = None
    if read_image:
        extract = lambda lines: (e, f"{ver} 第一期 {e:%Y-%m-%d %H:%M} 结束（服务器时间）") if (e := hub.parse_wuwa_poster_first_end(lines)) and e > now else None  # noqa: E731
        for what, zh, (page, title, imgs) in _iter_poster_doors(ver, now, tr, get, bili_get, site, failed, err_tpl="{zh}版本资讯帖取不到（{err}）"):
            had = len(failed)
            res = _poster_read(what, zh, page, title, imgs, read_image, tr, failed, extract, warn_down=False)
            if res is _AGENT_DOWN:
                _door(tr, what, f"长图没读出来：{failed[-1]}")
                break
            if res is not None:
                _door(tr, what, f"给出了 {ver} 第一期的结束时刻 {res:%m-%d %H:%M}")
                end = res
                break
            mine = "；".join(failed[had:])
            _door(tr, what, f"长图里没读到 {ver} 第一期的结束时刻" + (f"（{mine}）" if mine else ""))
    if end is not None and failed:
        from ark_relay.features import errwatch  # noqa: PLC0415
        # D210：前面数据源出错虽由后续门补到，仍必用纯中文 WARNING 直推群暴露异常
        log.warning("鸣潮 %s 版本第一期结束时刻有 %d 处没取到，由后续来源补上了\n%s",
                    ver, len(failed), "；".join(failed), extra=errwatch.no_hold())
    elif end is None and failed:
        # the first line is quoted in the daily report: no Latin letters
        log.warning("鸣潮 %s 版本第一期的结束时刻这次没读到，下期一行只能写官方未公告\n%s", ver, "；".join(failed))
    return end


def _wuwa_notice_start(b: Banner, maint: "tuple[str, datetime, datetime] | None") -> "datetime | None":
    """解析游戏公告里「X.Y版本更新后」卡池的实际开启时刻：
    当官网已有同版本且尚未结束的更新维护预告（maint[2] > now）时，返回维护结束时刻 maint[2]，
    避免维护期间把尚未开池的新版卡池误判为「当期已开、库街区漏池」。
    """
    if b.start is not None:
        return b.start
    if maint and b.start_note and f"{maint[0]}版本更新后" in b.start_note:
        return maint[2]
    return None


def _wuwa(now: datetime, notes: "dict[str, str] | None" = None,
          trace: "Trace | None" = None, read_image=None, kuro_get=None, bili_get=None,
          site_get=None
          ) -> "tuple[list[Banner], tuple[datetime | None, str] | None]":
    """Current banners come from the wiki homepage, the next one from the official
    bulletin. Neither needs a token.
    """
    tr = Trace.new() if trace is None else trace

    def post(path, payload=None):
        # data must not be None, or urllib sends a GET -- these two endpoints only
        # accept POST.
        h = dict(_WW_HDR, **({"Content-Type": "application/x-www-form-urlencoded"} if payload is not None else {}))
        return kuro_checked(hub._json(_KURO + path, _UA_BROWSER, urllib.parse.urlencode(payload).encode() if payload is not None else b"", h), path)

    cache: dict[str, str] = {}
    nameless: "dict[str, Exception]" = {}

    def name_of(eid: str) -> str:
        if eid not in cache:
            try:
                cache[eid] = str((post("/wiki/core/catalogue/item/getEntryDetail", {"id": eid})["data"] or {}).get("name") or "").strip()
            except Exception as e:   # said once the official notices are read (below)
                log.info("库街区条目 %s 查不到名字", eid, exc_info=True)
                nameless[eid], cache[eid] = e, ""
        return cache[eid]

    # Fetch the bulletin first: its 「全新角色」 section is the only authoritative basis
    # for telling a debut from a rerun. getPage gives only the banners and says nothing
    # about who is new; of the two banners in the first half of 3.6, 达妮娅 was a rerun.
    debut, notice_ok, notice_banners, body, notice, cur_ver = [], True, [], "", {}, None
    try:
        notice = hub._json(_WW_NOTICE, _UA_BROWSER, timeout=25)
        ver_notes = [(str(n.get("tabTitle") or ""), str(n.get("content") or ""))
                     for n in (notice.get("game") or []) if "版本内容说明" in str(n.get("tabTitle") or "")]
        body = newest_version(ver_notes)
        cur_ver = max(((int(m.group(1)), int(m.group(2))) for t, _ in ver_notes if (m := hub._VER.search(t))), default=None)
        debut, notice_banners = parse_wuwa_preview(body), parse_wuwa_notice_banners(notice)
    except Exception:
        notice_ok = False
        log.warning("鸣潮官方公告取不到，这一版分不出首发和复刻", exc_info=True)

    articles, maint = None, None
    _site_fetch = site_get if callable(site_get) else (lambda u: hub._text(u, _UA_BROWSER))
    try:
        articles = json.loads(_site_fetch(_WW_SITE_ARTICLES))
        if maint := wuwa_maintenance(articles, now, get=_site_fetch):
            tr.starts |= _stamps(maint[1]) | _stamps(maint[2])
            tr.src("鸣潮", "版本维护", _WW_SITE_ARTICLES, f"{maint[0]} 维护 {maint[1]:%Y-%m-%d %H:%M}~{maint[2]:%Y-%m-%d %H:%M}")
    except Exception:
        log.warning("鸣潮官网文章列表取不到", exc_info=True)

    # Unreadable raises (see _endfield): an empty return would read as "none".
    home = post("/wiki/core/homepage/getPage")
    pools = hub.parse_wuwa(home, name_of)
    if nameless:
        by_pool = {p: w for w, p in debut if p}
        for x in notice_banners:
            by_pool.setdefault(x.name, x.chars[0])
        named: dict[str, str] = {}
        for name, eid, a, b in wuwa_tabs(home)[0]:
            if eid in nameless and (who := by_pool.get(name)):
                pools.append(Banner("鸣潮", name, (_one_dot(who),), a, b))
                named[eid] = f"「{name}」{who}"
        for eid, e in nameless.items():
            if eid in named:
                # 库街区条目查不到角色名属于真实接口异常：靠官方公告补上后仍直推企微群暴露问题。
                log.warning("鸣潮：库街区条目 %s 查不到名字，按官方公告补上%s\n%s: %s", eid, named[eid], type(e).__name__, e)
            else:
                log.warning("库街区条目 %s 查不到名字", eid, exc_info=e)
    synth, debut_names = [], ({w for w, _ in debut} if notice_ok else set())
    for x in notice_banners:
        eff_start = _wuwa_notice_start(x, maint)
        if not (now <= x.end and (eff_start is None or eff_start <= now)) or (debut_names and not set(x.chars) & debut_names):
            continue
        tr.opened("鸣潮", x.name, "、".join(x.chars), x.start, x.end, _WW_NOTICE)
        if any(b.name == x.name or set(b.chars) & set(x.chars) for b in pools if hub.running(b, now)):
            continue
        synth.append(x)
        tr.src("鸣潮", "当期", _WW_NOTICE, f"{x.name} {'、'.join(x.chars)} {f'{x.start:%Y-%m-%d %H:%M}' if x.start else x.start_note}~{x.end:%Y-%m-%d %H:%M}")
        hub.official_fill("鸣潮", "库街区", x, "游戏公告", tr)
    pools += synth
    end = min((b.end for b in pools), default=None)

    # If the bulletin cannot be fetched, better to report one extra rerun than to lose
    # the countdown entirely -- the banners within a version all end at the same time
    # anyway, and the value of this line is mostly in that moment.
    # The same holds when the bulletin gave no debut (title or 「全新角色」 shape
    # changed): an empty debut list must not silently drop every running pool.
    names, split = {w for w, _ in debut}, notice_ok
    if notice_ok and pools and not debut:
        split = False
        why = ("没有标题含「版本内容说明」的公告" if not body else "版本说明里没有「全新角色」一节" if "全新角色" not in body
               else "「全新角色」一节里一个角色都没读出来（写法变了）")
        # the first line is quoted in the daily report: no Latin letters
        log.warning("鸣潮官方公告里读不出这一版的新角色（%s），分不出首发和复刻，在开的卡池全部照报", why)
    got = [b for b in pools if set(b.chars) & names] if split else pools
    for i, b in enumerate(got):
        if b not in synth and b.start <= now <= b.end:
            tr.ends |= _stamps(b.end)
            tr.src("鸣潮", "当期", _KURO + "/wiki/core/homepage/getPage", f"{b.name} {'、'.join(b.chars)} {b.start:%Y-%m-%d %H:%M}~{b.end:%Y-%m-%d %H:%M}")
            if other := next((x for x in notice_banners if x.name == b.name or set(x.chars) & set(b.chars)), None):
                tr.src("鸣潮", "游戏公告", _WW_NOTICE, f"{other.name} {'、'.join(other.chars)} {f'{other.start:%Y-%m-%d %H:%M}' if other.start else other.start_note}~{other.end:%Y-%m-%d %H:%M}")
            got[i], line = (crosscheck_fix("鸣潮", "库街区", b, "游戏公告", other, now, tr) if notice_ok
                            else (b, "鸣潮：游戏公告取不到，只有库街区一个来源 ✗"))
            tr.checks.append(line)

    # 组装二门（鸣潮官网）参数：优先复用本轮已拉取的 ArticleMenu 列表，零重复请求
    site_arg = (articles, site_get) if (articles is not None and site_get is not None) else (
        site_get if site_get is not None else (articles if articles is not None else True))
    live = {c for b in pools for c in b.chars}
    if rest := (upcoming(debut, live) if end and end > now else []):
        # The version bulletin names the second half and its banner but no time
        # (3.7 gives the banner name for the second character, nothing more). The
        # time is printed only once the in-game banner notice gives one.
        own_notice = lambda w, p: next((x for x in notice_banners if x.start is not None and x.start > now and (x.name == p or w in x.chars)), None)  # noqa: E731
        w0, p0 = rest[0]
        first = own_notice(w0, p0)
        at = first.start if first else None
        who_all = "、".join(f"{w}「{p}」" if p else w for w, p in rest)
        if at:
            tr.starts |= _stamps(at)
        tr.src("鸣潮", "预告", _WW_NOTICE, f"本版下半：{who_all}，" + (f"开 {at:%Y-%m-%d %H:%M}" if at else "开放时间公告未写"))
        if at is None and p0 and notice_ok:
            cur_ver_str = f"{cur_ver[0]}.{cur_ver[1]}" if cur_ver else None
            at = _wuwa_second_half(notice, p0, w0, now, end, read_image, notes, tr, kuro_get, bili_get, site=site_arg, cur_ver=cur_ver_str)
        if at is None or len(rest) == 1:
            return got, (at, who_all)
        if first is not None and "鸣潮" not in tr.until:
            tr.until["鸣潮"] = first.end
            tr.ends |= _stamps(first.end)
        until, more = tr.until.get("鸣潮"), []
        for w, p in rest[1:]:
            b = own_notice(w, p)
            st, who = (b.start if b is not None else at), (f"{w}「{p}」" if p else w)
            if st.date() != at.date():
                tr.src("鸣潮", "预告", _WW_NOTICE, f"本版下半另一池 {who} 开 {st:%Y-%m-%d %H:%M}，不是同一天，不算这次开池")
                continue
            en = b.end if b is not None else until
            more.append((st, who, en))
            tr.starts |= _stamps(st)
            if en is not None:
                tr.ends |= _stamps(en)
            tr.src("鸣潮", "预告", _WW_NOTICE if b is not None else "版本说明「全新角色」（与同半第一池同开同止）",
                   f"同日另一池：{who} 开 {st:%Y-%m-%d %H:%M}" + (f" 止 {en:%Y-%m-%d %H:%M}" if en else " 结束时刻未取到"))
        if more:
            tr.also["鸣潮"] = more
        return got, (at, f"{w0}「{p0}」" if p0 else w0)
    # Both halves are done: the next banner belongs to the next version, whose
    # bulletin is not out yet. The wiki marks the characters the publisher has
    # previewed (the teaser badge), and the site posts the maintenance window a
    # week ahead: both are published, so both are said - but no banner, no order
    # and no opening time, which neither gives.
    teased: list[str] = []
    try:
        page = post("/wiki/core/catalogue/item/getPage", {"catalogueId": _WW_CHAR_CATALOGUE, "page": 1, "limit": 100})
        current, text = live | {w for w, _ in debut}, _one_dot(body)
        badged = wuwa_teased((((page.get("data") or {}).get("results") or {}).get("records")) or [], now)
        src_url = _KURO + f"/wiki/core/catalogue/item/getPage catalogueId={_WW_CHAR_CATALOGUE}"
        if debut or text or (end and maint and end >= maint[1]):
            teased = [t for t in badged if t not in current and f"「{t}」" not in text]
            tr.src("鸣潮", "预告角色", src_url, "预告角标：" + ("、".join(teased) or "无"))
        elif badged:
            tr.src("鸣潮", "预告角色", src_url, "预告角标：" + "、".join(badged) + "（没有版本说明，也不是这一版最后半段，分不出是这一版还是下一版的，不报）")
    except Exception:
        log.warning("库街区角色图鉴取不到，预告角色这一项不出", exc_info=True)
    facts = (["官方已预告下一版新角色：" + "、".join(teased)] if teased else []) + (
        [f"{maint[0]} 版本更新维护 北京 {maint[1]:%m-%d %H:%M}～{maint[2]:%H:%M}"] if maint else [])
    if notes is not None and facts:
        notes["鸣潮"] = " · ".join(facts)
    # 若游戏公告已发布本版「X.Y版本更新后」首发新池，直接以维护结束时刻 + 公告结束时刻报下期，
    # 不必再扫前瞻长图/B站，也避免把联动池结束日误当首期结束日。
    maint_notices = [
        x for x in notice_banners
        if maint and _wuwa_notice_start(x, maint) == maint[2]
        and (not debut_names or set(x.chars) & debut_names)
    ]
    if maint and maint_notices:
        m0 = maint_notices[0]
        who0 = f"{'、'.join(m0.chars)}「{m0.name}」"
        tr.ends |= _stamps(m0.end)
        tr.until["鸣潮"] = m0.end
        tr.how["鸣潮"] = f"版本更新维护 {maint[1]:%m-%d %H:%M}～{maint[2]:%H:%M} 结束后开"
        tr.src("鸣潮", "游戏公告", _WW_NOTICE,
               f"{m0.name} {'、'.join(m0.chars)} {m0.start_note}~{m0.end:%Y-%m-%d %H:%M}")
        if len(maint_notices) > 1:
            more = []
            for mx in maint_notices[1:]:
                wmx = f"{'、'.join(mx.chars)}「{mx.name}」"
                tr.ends |= _stamps(mx.end)
                tr.src("鸣潮", "游戏公告", _WW_NOTICE,
                       f"{mx.name} {'、'.join(mx.chars)} {mx.start_note}~{mx.end:%Y-%m-%d %H:%M}")
                more.append((maint[2], wmx, mx.end))
            tr.also["鸣潮"] = more
        return got, (maint[2], who0)
    prev, phases = None, []
    try:
        get_ev = kuro_get or _kuro_default
        evs = (kuro_checked(get_ev(_KURO_NEWS, {"gameId": 3, "eventType": 2, "pageSize": 40}), "版本前瞻列表").get("data") or {}).get("list")
        prev = wuwa_version_preview(evs or [], lambda pid: _kuro_detail(get_ev, pid), now, cur_ver=cur_ver)
    except Exception:
        log.info("库街区版本前瞻取不到", exc_info=True)
    if prev and read_image:
        pver, _pday, pwhere, pimgs = prev
        # 优先扫 1080 宽主长图（卡池预告都在宽版长图里），省掉窄版装饰图的 OCR 时间
        long_imgs = sorted(((i, u, w, h) for i, (u, w, h) in enumerate(pimgs, 1) if h > 2.5 * max(w, 1)),
                           key=lambda x: (0 if x[2] >= 1000 else 1, x[0]))
        for idx, url, _w, _h in long_imgs:
            try:
                lines = read_image(url)
            except Exception:
                log.info("鸣潮 %s 版本前瞻第 %d 张长图读图失败", pver, idx, exc_info=True)
                continue
            if lines is None:
                break
            if phases := parse_wuwa_preview_poster(lines, teased=teased):
                tr.src("鸣潮", "版本前瞻长图", f"{pwhere} 第 {idx} 张图 {url}",
                       " / ".join(f"{w}「{p}」" for w, p in phases))
                break
    who1 = f"{phases[0][0]}「{phases[0][1]}」" if phases else ""
    p2_note = [f"第二期：{phases[1][1]} · {phases[1][0]}"] if len(phases) >= 2 else []
    if maint and (end1 := _wuwa_first_half_end(maint[0], now, read_image, tr, kuro_get, bili_get, site=site_arg)):
        tr.ends |= _stamps(end1)
        tr.until["鸣潮"] = end1
        tr.how["鸣潮"] = f"版本更新维护 {maint[1]:%m-%d %H:%M}～{maint[2]:%H:%M} 结束后开"
        return got, (maint[2], who1 or f"{maint[0]}版本第一期")
    if maint and who1:
        tr.how["鸣潮"] = f"版本更新维护 {maint[1]:%m-%d %H:%M}～{maint[2]:%H:%M} 结束后开"
        if notes is not None and p2_note:
            notes["鸣潮"] = " · ".join(p2_note)
        return got, (maint[2], who1)
    if not maint and prev:
        pver, pday, pwhere, _pimgs = prev
        tr.starts |= _stamps(pday)
        tr.src("鸣潮", "版本前瞻", pwhere, f"{pver}版本 {pday:%Y-%m-%d} 更新（官方版本前瞻，仅日期无具体时刻）")
        if notes is not None:
            notes["鸣潮"] = " · ".join([f"官方 {pver} 版本前瞻"] + (p2_note if who1 else facts))
        return got, (pday, who1 or f"{pver}版本第一期")
    return got, None
