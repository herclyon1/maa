"""Arknights, Endfield, and WuWa banner/calendar parsers, Skland client, and need-table builder."""
from __future__ import annotations

# ruff: noqa: PLC0415
import email.message
import gzip
import hashlib
import hmac
import http.client
import inspect
import io
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, require, run_parts, tmpdir

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

D = datetime
_AK_ITEM_TAB = re.compile(
    r'\\"cid\\":\\"(\d+)\\",\\"tab\\":\\"(\w+)\\",\\"sticky\\":(?:true|false),'
    r'\\"title\\":\\"([^"\\]+)\\",\\"author\\":\\"[^"\\]*\\",\\"displayTime\\":(\d+)'
)
_AK_TAB = {"0": "ANNOUNCEMENT", "1": "ACTIVITY", "2": "NEWS"}
_EF_NOW = D(2026, 11, 7, 23, 28)


# ------------------------------------------------------------ shared fixtures & stubs

def fx_root() -> Path: return fx_dir(Path(__file__), "fixtures")
def fxt(name: str, **kw) -> str: return (fx_root() / name).read_text(encoding="utf-8", **kw)
def fxj(name: str): return json.loads(fxt(name))
def ocr(name: str) -> list:
    from ark_relay.core.desktop import Line
    return [Line(**o) for o in fxj(name)]

def offline(*a, **k): raise OSError(f"offline: {a[0] if a else ''}")
def prts_503(*a, **k): raise OSError("503 Backend fetch failed")
def ts_cn(dt: datetime) -> int:
    from ark_relay.core.config import SERVER_TZ
    return int(dt.replace(tzinfo=SERVER_TZ).timestamp())


@contextmanager
def patched(obj, **attrs):
    real = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in real.items():
            setattr(obj, k, v)


@contextmanager
def rarity_seeded(b, seed=None):
    saved = dict(b._rarity_cache)
    b._rarity_cache.clear()
    b._rarity_cache.update(seed or {})
    try:
        yield
    finally:
        b._rarity_cache.clear()
        b._rarity_cache.update(saved)


class _LogCap(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.recs: list[logging.LogRecord] = []
    def emit(self, r): self.recs.append(r)
    def clear(self): self.recs.clear()
    def warnings(self) -> list[str]: return [r.getMessage() for r in self.recs if r.levelno >= logging.WARNING]
    def warned(self, p: str) -> int: return sum(1 for r in self.recs if r.levelno == logging.WARNING and p in r.getMessage())
    def warned_exc(self, p: str) -> int:
        return sum(1 for r in self.recs if r.levelno == logging.WARNING and (p in r.getMessage() or (r.exc_info and p in str(r.exc_info[1]))))
    def warned_msgs(self, p: str) -> list[str]: return [r.getMessage() for r in self.recs if r.levelno == logging.WARNING and p in r.getMessage()]


@contextmanager
def cap_logs(logger):
    cap, old_lvl, old_prop = _LogCap(), logger.level, logger.propagate
    logger.addHandler(cap)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    try:
        yield cap
    finally:
        logger.removeHandler(cap)
        logger.setLevel(old_lvl)
        logger.propagate = old_prop


def error_of(fn, *exc):
    try:
        fn()
    except exc as e:
        return e
    return None


def raised(fn, *exc) -> str:
    e = error_of(fn, *exc)
    return "no error" if e is None else type(e).__name__


def block_of(text: str, game: str) -> str:
    out: list[str] = []
    for line in text.split("\n"):
        if line in ("明日方舟", "鸣潮", "终末地"):
            if out:
                break
            if line == game:
                out.append(line)
        elif out:
            out.append(line)
    return "\n".join(out)


class Body:
    status = 200
    headers: dict = {}
    def __init__(self, body: bytes): self.body = body
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self.body


def ak_cms(html_body: str) -> str:
    return json.dumps({"code": 0, "data": {"data": html_body}}, ensure_ascii=False)


def ak_lists(page: str) -> dict:
    out, seen = {}, set()
    for cid, tab, title, ts in _AK_ITEM_TAB.findall(page):
        if cid not in seen:
            seen.add(cid)
            out.setdefault(_AK_TAB.get(tab, tab), []).append((cid, title, int(ts)))
    return {k: sorted(v, key=lambda it: -it[2]) for k, v in out.items()}


def ak_site(lists: dict, posts: dict, calls: list | None = None):
    def get(u: str) -> str:
        if calls is not None:
            calls.append(u)
        if u.startswith("https://ak.hypergryph.com/api/news?"):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
            items, n = lists.get(q["category"][0], []), int(q["page"][0])
            chunk = items[(n - 1) * 6:n * 6]
            return json.dumps({"code": 0, "data": {
                "list": [{"cid": c, "title": t, "displayTime": ts} for c, t, ts in chunk],
                "end": n * 6 >= len(items)}}, ensure_ascii=False)
        m = re.match(r"https://web-news\.hypergryph\.com/api/bulletin/(\w+)\?.*code=arknights$", u)
        if m:
            raw = posts.get(m.group(1), "")
            return raw if raw.startswith("{") else ak_cms(raw)
        raise OSError(f"offline: {u}")
    return get


def ak_site_1006():
    return ak_site(ak_lists(fxt("ak-history-news-2026-10-06.txt")), {"5101": fxt("ak-post-5101.json")})


def ak_offline(b, now, prts_rows, get=None, rarity=None):
    tr = b.Trace.new()
    txt = offline if get is None else (lambda u, *a, **k: get(u))
    with patched(b, _ak_prts_rows=lambda tr: list(prts_rows), _json=offline, _text=txt), rarity_seeded(b, rarity), cap_logs(b.log) as cap:
        try:
            out = b._arknights(now, trace=tr)
        except Exception as e:  # noqa: BLE001
            out = e
    return out, tr, cap


def collect_offline(b, now, prts_rows, rarity=None, sk_get=None):
    failed, tr = [], b.Trace.new()
    with patched(b, _ak_prts_rows=lambda tr: list(prts_rows), _json=offline, _text=offline,
                 _wuwa=lambda *a, **k: ([], None), endfield_next_from_news=lambda now: None), rarity_seeded(b, rarity), cap_logs(b.log) as cap:
        rows, nxt = b.collect(now, sk_get=sk_get, failed=failed, trace=tr)
        text = b.render(rows, now, nxt, {}, tr, failed, {})
    return rows, nxt, failed, text, cap


def sk_wiki(pools, name: str):
    return lambda path: {"data": {"list": pools}} if path == "/web/v1/wiki/char-pool" else {"data": {"item": {"name": name}}}


def ef_bulletin_html() -> str:
    acc: list = []
    def walk(o):
        if isinstance(o, dict):
            if "版本更新说明" in str(o.get("header") or o.get("title") or ""):
                acc.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(fxj("ef_bulletin_full_2026-09-03.json"))
    return str(((acc[0].get("data") or {}).get("html")) or acc[0].get("html") or "") if acc else ""


def ef_pages(b, briefing: bool = True, bundle: str | None = None) -> dict[str, str]:
    pages = {b._EF_CMS_LIST.format(page=1): fxt("ef-1107/cms_list_p1.json")}
    for cid in ("7204", "8548", "2650"):
        pages[b._EF_CMS_POST.format(cid=cid)] = fxt(f"ef-1107/cms_{cid}.json")
    if briefing:
        pg = fxt("ef-briefing-v1d6/latest.html")
        pages[b._EF_BRIEFING] = pg
        pages[b._EF_BRIEFING_JS.search(pg).group(1)] = bundle or fxt("ef-briefing-v1d6/bundle.js")
    return pages


def ef_run(b, now, *, sk=None, bulletin_html=None, bulletin_title="「x」版本更新说明", pages=None,
           pool_ends=None, failed=None, trace=None, notes=None):
    tr = trace if trace is not None else b.Trace.new()
    js = lambda u, *a, **k: {"data": {"list": [{"title": bulletin_title, "data": {"html": bulletin_html}}]}} if (u == b._EF_BULLETIN and bulletin_html is not None) else offline(u)  # noqa: E731
    txt = lambda u, *a, **k: pages[u] if (pages and u in pages) else offline(u)  # noqa: E731
    kw = {"endfield_pool_ends": pool_ends} if pool_ends is not None else {}
    with patched(b, _json=js, _text=txt, endfield_next_from_news=lambda now: None, **kw), cap_logs(b.log) as cap:
        try:
            out = b._endfield(None, sk or (lambda p: {"data": {"list": []}}), now, trace=tr, failed=failed, notes=notes)
        except Exception as e:  # noqa: BLE001
            out = e
    return out, tr, cap


def ef_1107(b, now=_EF_NOW, *, pages=None, bulletin: bool = True, failed=None, sk=None):
    html = fxj("ef-1107/bulletin.json")["data"]["list"][0]["data"]["html"] if bulletin else None
    out, tr, cap = ef_run(b, now, sk=sk, bulletin_html=html, bulletin_title="版本更新说明",
                          pages=ef_pages(b) if pages is None else pages, failed=failed)
    return out[0], out[1], tr, cap


def ww_history_doors(hx, fetched=None):
    from ark_relay.features import banners as _b
    def hist_get(path, payload):
        if fetched is not None:
            fetched.append(path)
        if "findEventList" in path:
            return {"data": {"list": hx["events"]}}
        return {"data": {"postDetail": {"postContent": [{"contentType": 1, "content": hx["details"][str(payload["postId"])]["postContent"][0]["content"]}]}}}
    def aget(url):
        if url == _b._WW_SITE_ARTICLES:
            return json.dumps(hx["articles"])
        return json.dumps({"articleContent": hx["article_text"][url.rsplit("/", 1)[1].split(".")[0]]})
    return hist_get, aget


def bili_stub(feed, asked=None):
    def get(url, cookie):
        if asked is not None:
            asked.append(url)
        if "finger/spi" in url:
            return {"data": {"b_3": "B3", "b_4": "B4=="}}
        if "/nav" in url:
            return {"data": {"wbi_img": {"img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                                         "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"}}}
        return feed
    return get


# ------------------------------------------------------------ 1. render / supervision / continuity / retry

def _part_render_supervision_and_continuity():
    """Cross-game render, scheduling, group notice, source gate, crosscheck/fix, HTTP retry, continuity."""
    import ark_relay.features.banners as _b
    from ark_relay.features.banners import Banner, Trace, group_notice, newest_version, opening_tomorrow, render, upcoming

    # newest_version, upcoming, split_who, running(start=None)
    for lbl, got, want in (
        ("newest 3.6<3.7", newest_version([("「甲」3.6版本内容说明", "旧"), ("「乙」3.7版本内容说明", "新")]), "新"),
        ("newest reversed", newest_version([("「乙」3.7版本内容说明", "新"), ("「甲」3.6版本内容说明", "旧")]), "新"),
        ("newest 9.9<10.0", newest_version([("9.9版本内容说明", "旧"), ("10.0版本内容说明", "新")]), "新"),
        ("newest empty", newest_version([]), ""),
        ("upcoming last", upcoming([("诀", "临渊望北"), ("梨诺", "晨星于此闪耀")], {"梨诺"}), []),
        ("upcoming next", upcoming([("诀", "临渊望北"), ("梨诺", "晨星于此闪耀")], {"诀"}), [("梨诺", "晨星于此闪耀")]),
        ("upcoming wuwa", upcoming([("清宵", "仙风玉影水天清"), ("景燃", "身赴三途")], {"清宵", "达妮娅"}), [("景燃", "身赴三途")]),
        ("upcoming empty", upcoming([("清宵", "仙风玉影水天清")], set()), []),
        ("split_who", (_b.split_who("明河「烟火邀星河」"), _b.split_who("3.8版本第一期"), _b.split_who("")),
         (("明河", "烟火邀星河"), ("3.8版本第一期", ""), ("", ""))),
    ):
        check(lbl, got, want)
    after_upd = Banner("鸣潮", "某池", ("某人",), None, D(2026, 10, 22, 9, 59, 59), "3.7版本更新后")
    check("running start=None", (_b.running(after_upd, D(2026, 10, 10, 12)),
          "· 当期：某池 · 某人 · 北京 10-22 09:59 结束" in render([after_upd], D(2026, 10, 10, 12), {}, {})), (True, True))

    # render: changeover, split times, 09-30 exact snapshot, untimed/nameless/date-only/empty, notes/leads/failed, tr.until
    now, now30 = D(2026, 8, 31), D(2026, 9, 30, 23, 1, 41)
    qing = Banner("鸣潮", "仙风玉影水天清", ("清宵",), D(2026, 8, 20, 11), D(2026, 9, 10, 9, 59, 59))
    xin = Banner("鸣潮", "但愿长圆如此夜", ("心",), D(2026, 9, 30, 11), D(2026, 10, 22, 9, 59, 59))
    out = render([qing], now, {"鸣潮": (D(2026, 9, 10, 10), "景燃「身赴三途」")})
    both = render([qing], now, {"鸣潮": (D(2026, 9, 12, 10), "景燃「身赴三途」"), "明日方舟": (D(2026, 9, 4, 12), "结城理「石白深蓝之夜」")})
    snap30 = render([xin], now30, {"鸣潮": (None, "锁暝「余心所向九死未悔」")})
    blind = render([], now, {"终末地": (D(2026, 9, 2, 6), "")})
    dateonly = render([], now, {"明日方舟": (D(2026, 9, 4), "结城理「石白深蓝之夜」")})
    teased = render([], now30, {}, notes={"鸣潮": "官方已预告下一版新角色：心、锁暝 · 3.7 版本更新维护 北京 09-30 04:00～11:00"})
    note_nd = render([], D(2026, 9, 12, 12), {"鸣潮": (D(2026, 9, 29, 11, 59, 59), "")}, notes={"鸣潮": "官方已预告下一版新角色：心、锁暝"})
    lead_o = render([], D(2026, 10, 1, 0, 30), {}, leads={"明日方舟": "昨日海 · 10 月上旬 · 官方通讯：有新干员，寻访未公告"}, trace=Trace.new())
    with cap_logs(_b.log) as cap_fail:
        lost = render([], now30, {}, failed=["终末地（森空岛登录失败）"])
    tr_u = Trace.new()
    tr_u.starts.add("10-22 10:00"); tr_u.ends.add("11-11 11:59"); tr_u.until["鸣潮"] = D(2026, 11, 11, 11, 59)
    out_u = render([xin], D(2026, 10, 1, 2, 30), {"鸣潮": (D(2026, 10, 22, 10), "锁暝「余心所向九死未悔」")}, {}, tr_u)
    out_f = render([xin], D(2026, 10, 1, 2, 30), {"鸣潮": (D(2026, 10, 22, 10), "锁暝「余心所向九死未悔」")}, {}, Trace.new())
    blns = both.splitlines()
    check("09-30 exact snapshot", snap30, "\n".join((
        "🎴 卡池（时间为北京时间）", "明日方舟", "· 当期无新角色卡池", "· 下期：官方未公告",
        "鸣潮", "· 当期：但愿长圆如此夜 · 心 · 北京 10-22 09:59 结束 · 剩 21 天 10 小时",
        "· 下期：余心所向九死未悔 · 锁暝 · 开始时间官方未公布", "终末地", "· 当期无新角色卡池", "· 下期：官方未公告")))
    for lbl, got, want in (
        ("changeover + order", ([ln for ln in out.splitlines()[1:] if not ln.startswith("·")],
         "· 当期：仙风玉影水天清 · 清宵 · 北京 09-10 09:59 换池 · 剩 10 天 9 小时" in out, "· 下期：身赴三途 · 景燃 · 换池时开" in out, "达妮娅" in out),
         (["明日方舟", "鸣潮", "终末地"], True, True, False)),
        ("separate end/start", (blns[blns.index("明日方舟") + 1:blns.index("鸣潮")], "北京 09-10 09:59 结束" in both, "北京 09-12 10:00 开" in both),
         (["· 当期无新角色卡池", "· 下期：石白深蓝之夜 · 结城理 · 北京 09-04 12:00 开"], True, True)),
        ("nameless/date-only/all-empty", ("终末地\n· 当期无新角色卡池\n· 下期：官方未公告" in blind and "09-02" not in blind,
         "00:00" not in dateonly and "· 下期：石白深蓝之夜 · 结城理 · 北京 09-04 开" in dateonly,
         render([], now, {}) == "🎴 卡池（时间为北京时间）\n" + "\n".join(f"{g}\n· 当期无新角色卡池\n· 下期：官方未公告" for g in ("明日方舟", "鸣潮", "终末地"))),
         (True, True, True)),
        ("no-guess + notes + lead + failed", ([w for w in ("按规律", "推算", "一图流", "实测", "预测", "结束即开", "维护结束后开", "前瞻", "约") if w in snap30 + teased + lost],
         "· 下期：官方未公告 · 官方已预告下一版新角色：心、锁暝 · 3.7 版本更新维护 北京 09-30 04:00～11:00" in teased,
         "· 下期：官方未公告 · 官方已预告下一版新角色：心、锁暝" in note_nd and "09-29" not in note_nd,
         "· 下期：昨日海 · 10 月上旬 · 官方通讯：有新干员，寻访未公告" in lead_o,
         "终末地\n· 卡池：没取到（森空岛登录失败；原因已推群）" in lost and "当期无新角色卡池" not in lost.split("终末地")[-1],
         cap_fail.warned("终末地（森空岛登录失败）")), ([], True, True, True, True, 1)),
        ("explicit next end vs fold", ("· 下期：余心所向九死未悔 · 锁暝 · 北京 10-22 10:00 开 · 11-11 11:59 结束" in out_u, "换池时开" in out_u, tr_u.withheld, "换池时开" in out_f),
         (True, False, [], True)),
    ):
        check(lbl, got, want)

    # opening_tomorrow & group_notice
    eve = D(2026, 8, 31, 21, 30)
    two = opening_tomorrow(eve, {"明日方舟": (D(2026, 9, 1), "P3R联动"), "鸣潮": (D(2026, 9, 1, 11), "景燃「身赴三途」")})
    t2, b2 = group_notice(two)
    one_d = opening_tomorrow(D(2026, 10, 8, 21, 45), {"明日方舟": (D(2026, 10, 9, 12), "克莱门莎「海渊巡游」")})
    check("opening_tomorrow & group_notice",
          ([g for g, _, _ in opening_tomorrow(eve, {"终末地": (D(2026, 9, 2, 6), "提弗洛斯"), "明日方舟": (D(2026, 9, 1), "P3R联动"), "鸣潮": (D(2026, 8, 31, 23), "景燃")})],
           opening_tomorrow(eve, {}), opening_tomorrow(eve, {"鸣潮": (None, "锁暝「余心所向九死未悔」")}),
           opening_tomorrow(D(2026, 9, 29, 21, 30), {"终末地": (D(2026, 9, 30, 11, 59, 59), "")}),
           [g for g, _, _ in two], t2, "00:00" not in b2 and "09-01 11:00" in b2 and "UP：景燃" in b2 and "卡池：身赴三途" in b2, group_notice([]),
           group_notice(one_d)[1], group_notice(one_d, {("明日方舟", "克莱门莎「海渊巡游」"): D(2026, 10, 23, 3, 59)})[1]),
          (["明日方舟"], [], [], [], ["明日方舟", "鸣潮"], "🎴 明天开新卡池：明日方舟、鸣潮", True, ("", ""),
           "卡池：海渊巡游\nUP：克莱门莎\n开始：10-09 12:00（北京时间）\n结束：（结束时间未取到）",
           "卡池：海渊巡游\nUP：克莱门莎\n开始：10-09 12:00（北京时间）\n结束：10-23 03:59（北京时间）"))

    # gate_preview, render withholding, save_trace
    tr = Trace.new()
    tr.ends |= {"09-18", "09-18 03:59"}; tr.starts |= {"09-24", "09-24 12:00"}
    check("gate_preview rules", [bool(_b.gate_preview(ln, tr)) for ln in (
        "· 预告　09-18 03:59 之后开（还有 5 天）　下一池官方还没公告",
        "· 预告　当期 09-18 03:59 结束（还有 5 天）　下一池官方还没公告",
        "· 下期：绚丽异彩 · 伊冯 · 北京 09-24 12:00 开",
        "· 下期：09-16 19:00（版本 09-29 更新前 13 天，按规律）",
        "· 下期：官方未公告")], [True, False, False, True, False])
    with cap_logs(_b.log) as cap_g:
        tr_w = Trace.new()
        ow = render([], now30, {"明日方舟": (D(2026, 10, 9, 16), "某人「某池」")}, trace=tr_w)
        on = render([], D(2026, 9, 12, 12), {}, notes={"明日方舟": "09-18 03:59 之后开"}, trace=tr)
    sd = tmpdir()
    tr2 = Trace.new(); tr2.checks.append("鸣潮：库街区=游戏公告 ✓"); tr2.src("鸣潮", "当期", "库街区", "身赴三途 景燃")
    c_ban = Banner("鸣潮", "身赴三途", ("景燃",), D(2026, 9, 10, 10), D(2026, 9, 29, 11, 59, 59))
    o2 = render([c_ban], D(2026, 9, 12, 12), {}, trace=tr2)
    _b.save_trace(sd, D(2026, 9, 12, 12), o2, tr2)
    with cap_logs(_b.log):
        _b.save_trace(Path("/nonexistent/x"), D(2026, 9, 12, 12), o2, tr2)
    sv = json.loads((sd / "banners" / "2026-09-12.json").read_text(encoding="utf-8"))
    check("render gate WARNING + save_trace",
          ("没通过来源核对" not in ow and "某池" not in ow, len(tr_w.withheld), [r.levelno for r in cap_g.recs if "没通过来源核对" in r.getMessage()],
           "已扣下" not in on and "09-18" not in on, len(tr.withheld), "核对　" in o2, sv["sources"], sv["checks"], sv["text"] == o2),
          (True, 1, [logging.WARNING, logging.WARNING], True, 1, False, ["鸣潮｜当期｜库街区｜身赴三途 景燃"], ["鸣潮：库街区=游戏公告 ✓"], True))

    # crosscheck, crosscheck_fix, name_cut_short
    a = Banner("明日方舟", "石白深蓝之夜", ("结城理",), D(2026, 9, 4, 12), D(2026, 9, 18, 3, 59))
    e1 = Banner("终末地", "冬猎", ("提弗洛斯",), D(2026, 9, 2, 11, 30), D(2026, 9, 30, 11, 59, 59))
    fix_now, ww_now = D(2026, 11, 9, 21, 46), D(2026, 11, 12, 11, 38)
    wiki = Banner("终末地", "烟火邀星河", ("明河",), D(2026, 11, 9), D(2026, 11, 25, 6))
    kuro = Banner("鸣潮", "盛放于昨日梦土的", ("莉莉",), D(2026, 11, 12, 11), D(2026, 12, 3, 9, 59, 59))
    game = Banner("鸣潮", "盛放于昨日梦土的花朵", ("莉莉",), None, D(2026, 12, 3, 9, 59), start_note="版本更新后")
    tr_f1, tr_f2 = Trace.new(), Trace.new()
    bf1, lf1 = _b.crosscheck_fix("终末地", "森空岛", wiki, "公告", replace(wiki, start=D(2026, 11, 5, 12)), fix_now, tr_f1)
    bf2, lf2 = _b.crosscheck_fix("终末地", "森空岛", wiki, "公告", replace(wiki, end=D(2026, 11, 26, 6)), fix_now, tr_f2)
    bf3, lf3 = _b.crosscheck_fix("终末地", "森空岛", wiki, "公告", replace(wiki, start=D(2026, 11, 5, 12), end=D(2026, 11, 26, 6)), fix_now)
    bf4, lf4 = _b.crosscheck_fix("终末地", "森空岛", wiki, "公告", replace(wiki, start=None, start_note="版本更新后", end=D(2026, 11, 26, 6)), fix_now)
    bn1, ln1 = _b.crosscheck_fix("鸣潮", "库街区", kuro, "游戏公告", game, ww_now)
    bn2, ln2 = _b.crosscheck_fix("鸣潮", "库街区", kuro, "游戏公告", replace(game, end=D(2026, 12, 4, 9, 59)), ww_now)
    check("crosscheck & crosscheck_fix & name_cut_short",
          (_b.crosscheck("明日方舟", "PRTS", a, "官网公告", a),
           "结束 PRTS 09-18 03:59 / 官网公告 09-19 03:59" in _b.crosscheck("明日方舟", "PRTS", a, "官网公告", replace(a, end=D(2026, 9, 19, 3, 59))),
           _b.crosscheck("明日方舟", "PRTS", a, "官网公告", None).endswith("找不到 ✗"),
           _b.crosscheck("鸣潮", "库街区", c_ban, "游戏公告", replace(c_ban, start=D(2026, 9, 10))),
           _b.crosscheck("终末地", "森空岛", e1, "公告", replace(e1, end=D(2026, 9, 30, 11, 59))),
           (bf1.start, tr_f1.ends, lf1.endswith("已按公告补正 ✓")),
           (bf2.end, "11-26 06:00" in tr_f2.ends, "结束不同" in lf2),
           (bf3.start, bf3.end, "开始、结束都不同" in lf3),
           (bf4.start, bf4.end, lf4.endswith("已按公告补正 ✓（公告开始写「版本更新后」，只核了结束）")),
           (bn1.name, "池名不同" in ln1, bn2.name, bn2.end, "池名、结束都不同" in ln2),
           (_b.name_cut_short("【限定寻访】盛放于昨日", "盛放于昨日梦土"), _b.name_cut_short("盛放于昨日", "盛放于昨日"))),
          ("明日方舟：PRTS=官网公告 ✓", True, True, "鸣潮：库街区=游戏公告 ✓", "终末地：森空岛=公告 ✓",
           (D(2026, 11, 5, 12), set(), True), (D(2026, 11, 26, 6), True, True),
           (D(2026, 11, 5, 12), D(2026, 11, 26, 6), True), (wiki.start, D(2026, 11, 26, 6), True),
           ("盛放于昨日梦土的花朵", True, "盛放于昨日梦土的花朵", D(2026, 12, 4, 9, 59), True), (True, False)))
    noops = [
        ("鸣潮", "库街区", "游戏公告", ww_now, replace(kuro, name="盛放于昨日梦土的花朵"), replace(game, name="盛放于昨日梦土的")),
        ("鸣潮", "库街区", "游戏公告", ww_now, replace(kuro, name="盛放于"), game),
        ("鸣潮", "库街区", "游戏公告", ww_now, replace(kuro, name="盛放于昨日的雪"), game),
        ("鸣潮", "库街区", "游戏公告", ww_now, kuro, replace(game, chars=("别人",))),
        ("终末地", "森空岛", "公告", fix_now, wiki, replace(wiki, start=D(2026, 11, 10, 12))),
        ("终末地", "森空岛", "公告", fix_now, wiki, replace(wiki, end=D(2026, 11, 9, 12))),
        ("终末地", "森空岛", "公告", fix_now, wiki, replace(wiki, name="另一个池", start=D(2026, 11, 5, 12))),
        ("终末地", "森空岛", "公告", fix_now, wiki, replace(wiki, chars=("祀",), end=D(2026, 11, 26, 6))),
        ("终末地", "森空岛", "公告", fix_now, wiki, None),
        ("终末地", "森空岛", "公告", fix_now, wiki, wiki),
    ]
    check("crosscheck_fix 10 no-op guards",
          all(_b.crosscheck_fix(g, s1, x, s2, y, at) == (x, _b.crosscheck(g, s1, x, s2, y)) for g, s1, s2, at, x, y in noops), True)

    # _text HTTP retry policy
    def run_retry(*answers):
        seq, calls, pauses = list(answers), [], []
        def fake(req, timeout=None):
            calls.append(req.full_url)
            a = seq.pop(0)
            if isinstance(a, BaseException):
                raise a
            return Body(a)
        with patched(urllib.request, urlopen=fake), patched(_b, _pause=pauses.append), cap_logs(_b.log) as cap:
            try:
                res = _b._text("https://example.invalid/x", "ua")
            except Exception as e:  # noqa: BLE001
                res = type(e).__name__
        return res, len(calls), pauses, [r.levelno for r in cap.recs if "再读一次" in r.getMessage()]
    check("HTTP retry policy",
          (run_retry(http.client.IncompleteRead(b"half"), b"whole"),
           run_retry(TimeoutError("t"), urllib.error.URLError("r"))[:2],
           run_retry(urllib.error.HTTPError("https://example.invalid/x", 404, "nf", {}, None))[:2],
           run_retry(urllib.error.HTTPError("https://example.invalid/x", 503, "busy", {}, None), b"whole")[:2],
           run_retry(ValueError("odd"))[:2]),
          (("whole", 2, [_b._RETRY_PAUSE], [logging.INFO]), ("URLError", 2), ("HTTPError", 1), ("whole", 2), ("ValueError", 1)))

    # check_continuity gate & collect integration
    csd = tmpdir()
    (csd / "banners").mkdir()
    snap = lambda day, nxt, until=None, raw=None: (csd / "banners" / f"{day}.json").write_text(raw if raw is not None else json.dumps({"next": nxt, "until": until or {}}, ensure_ascii=False), encoding="utf-8")  # noqa: E731
    def gate(rows, failed=None):
        tr_g, fl = Trace.new(), [] if failed is None else failed
        with cap_logs(_b.log) as cap_g:
            _b.check_continuity(csd, _EF_NOW, rows, fl, tr_g)
        return rows, fl, tr_g, cap_g
    snap("2026-11-05", {}, raw="[]")
    snap("2026-11-04", {"鸣潮": ["bad"], "终末地": ["2026-11-05 12:00", "明河「烟火邀星河」"]})
    with cap_logs(_b.log) as bad:
        check("快照结构异常不拖垮相邻日期或其他游戏", list(_b._announced(csd, _EF_NOW)), ["终末地"])
        _b._announced(csd, _EF_NOW)
    check("损坏的文件和单条预告各报一次", len(bad.warned_msgs("卡池")), 2)
    snap("2026-11-04", {"终末地": ["2026-11-05 12:00", "明河「烟火邀星河」"], "鸣潮": [None, "锁暝"]})
    snap("2026-11-05", {}, raw="{broken")
    r_l, fl_l, tr_l, cap_l = gate([])
    ming = Banner("终末地", "烟火邀星河", ("明河",), D(2026, 11, 5, 12), D(2026, 11, 26, 6))
    r_ok, r_sk = [r[1] for r in gate([ming])[2].continuity], gate([], ["终末地（没有森空岛令牌）"])[2].continuity
    snap("2026-11-04", {"终末地": ["2026-11-05 12:00", "明河「烟火邀星河」"]}, {"终末地": "2026-11-26 06:00"})
    r_u, fl_u, tr_u2, cap_u = gate([])
    snap("2026-11-04", {"终末地": ["2026-11-05 12:00", "明河「烟火邀星河」"]})
    (csd / "banners" / "history.json").write_text(json.dumps({"终末地": {"丹青渡|明河「烟火邀星河」": [["2026-11-05 12:00", "2026-11-26 06:00"]]}}, ensure_ascii=False), encoding="utf-8")
    r_h = [(b.name, b.end) for b in gate([])[0]]
    (csd / "banners" / "history.json").write_text("{broken", encoding="utf-8")
    snap("2026-11-04", {"终末地": ["2026-11-08 12:00", "明河「烟火邀星河」"], "明日方舟": ["2026-11-07 00:00", "「新年限定」"], "鸣潮": ["2026-10-20 10:00", "3.8版本第一期"]}, {"明日方舟": "2026-11-21 03:59"})
    c_skip = gate([])[2].continuity
    snap("2026-11-04", {"鸣潮": ["2026-11-06 10:00", "3.8版本第一期"], "终末地": ["2026-11-01 12:00", "x「y」"]}, {"终末地": "2026-11-03 12:00"})
    c_nameless = [r[:2] for r in gate([Banner("鸣潮", "某池", ("某人",), D(2026, 11, 6, 10), D(2026, 11, 27, 9, 59))])[2].continuity]
    snap("2026-11-04", {"鸣潮": ["bad", "x"]})
    c_badts = gate([])[2].continuity
    snap("2026-11-04", {"终末地": ["2026-11-05 12:00", "明河「烟火邀星河」"], "明日方舟": ["2026-11-06 16:00", "某人「某池」"]})
    fl2, tr_c = [], Trace.new()
    with patched(_b, _ak_prts_rows=lambda tr: [], _wuwa=lambda *a, **k: ([], None), _json=offline, _text=offline), cap_logs(_b.log):
        _b.collect(_EF_NOW, sk_get=lambda p: {"data": {"list": []}}, failed=fl2, trace=tr_c, state_dir=csd)
    tr_c.until["明日方舟"] = D(2026, 11, 21, 3, 59)
    sd2 = tmpdir()
    _b.save_trace(sd2, _EF_NOW, "🎴", tr_c)
    sv2 = json.loads((sd2 / "banners" / f"{_EF_NOW:%Y-%m-%d}.json").read_text(encoding="utf-8"))
    check("continuity gate lost / ok / recover(until+history) / skips / collect+save_trace",
          (fl_l, block_of(render(r_l, _EF_NOW, {}, {}, tr_l, fl_l), "终末地"), bool(cap_l.warned_msgs("之前预告")), [r[1] for r in tr_l.continuity],
           r_ok, r_sk, [(b.name, b.end) for b in r_u], fl_u, len(cap_u.warned_msgs("之前预告")), [r[1] for r in tr_u2.continuity],
           r_h, c_skip, c_nameless, c_badts, [r[:2] for r in tr_c.continuity], sv2["until"], [r[1] for r in sv2["continuity"]]),
          (["终末地（11-05 12:00 已预告开的明河「烟火邀星河」）"],
           "终末地\n· 卡池：没取到（11-05 12:00 已预告开的明河「烟火邀星河」；原因已推群）", True, ["lost"],
           ["ok"], [], [("烟火邀星河", D(2026, 11, 26, 6))], [], 1, ["recovered"],
           [("烟火邀星河", D(2026, 11, 26, 6))], [], [["鸣潮", "ok"]], [], [["明日方舟", "lost"]], {"明日方舟": "2026-11-21 03:59"}, ["lost"]))


# ------------------------------------------------------------ 2. Arknights

def _part_arknights_banners():
    """Arknights PRTS/HTML fallback, rarity guard, official+in-game dual check, comm lead, history."""
    import ark_relay.features.banners as _b
    from ark_relay.core import texts
    from ark_relay.features.banners import Banner, Trace, debut_only, opening_tomorrow, parse_arknights, render

    ak_next = lambda now, get: min(((st, w) for st, w, _, _, _ in _b.arknights_banner_posts(now, get) if st > now), default=None)  # noqa: E731

    # PRTS wikitext & HTML parsing + six_star_only + 503 page fallback
    wt, page = fxt("prts_limited.wikitext"), fxt("prts_limited_page.html")
    ak, fresh = parse_arknights(wt), debut_only(parse_arknights(wt))
    rows_h, rar_h = _b.parse_arknights_html(page)
    both_k = {(b.name, b.start) for b in rows_h} & {(b.name, b.start) for b in ak}
    fake_prts = lambda n: {"予愿安洁莉娜": "|稀有度=5", "珊比": "|稀有度=5", "嘉辛塔": "|稀有度=4"}.get(n, "")  # noqa: E731
    check("PRTS wikitext/HTML/debut_only/six_star_only",
          (urllib.parse.parse_qs(urllib.parse.urlparse(_b._PRTS + urllib.parse.quote(_b._AK_PAGES[0])).query).get("page"),
           len(_b._AK_PAGES), len(ak), [(b.start, b.end) for b in ak if b.name == "雪融之诺 复刻"],
           (ak[-1].name, len(ak[-1].chars)), [b for b in fresh if b.name == "联合行动23" or "复刻" in b.name],
           next(b.chars for b in fresh if b.name == "【限定寻访·夏季】车辙与风的归所"),
           _b.six_star_only(Banner("明日方舟", "x", ("予愿安洁莉娜", "珊比", "嘉辛塔"), D(2026, 8, 1), D(2026, 8, 15)), fake_prts).chars,
           _b.six_star_only(Banner("明日方舟", "x", ("无名",), D(2026, 8, 1), D(2026, 8, 15)), fake_prts).chars,
           len(rows_h), rows_h[-1].name, (rar_h["结城理"], rar_h["埃癸斯"]),
           [b for b in rows_h if (b.name, b.start) in both_k] == [b for b in ak if (b.name, b.start) in both_k],
           _b.parse_arknights_html("<html><tr><td>x</td></tr></html>")),
          (["卡池一览/限时寻访"], 1, 164, [(D(2022, 12, 1, 16), D(2022, 12, 15, 3, 59))], ("联合行动23", 10), [],
           ("予愿安洁莉娜", "珊比", "嘉辛塔"), ("予愿安洁莉娜", "珊比"), (), 6, "石白深蓝之夜", (5, 4), True, ([], {})))

    def run_prts(pt, at):
        seen, tr = [], Trace.new()
        with patched(_b, _json=prts_503, _text=lambda u, *a, **k: (seen.append(u), pt if (u.startswith(_b._PRTS_PAGE) and pt is not None) else offline(u))[1]), \
                rarity_seeded(_b), cap_logs(_b.log) as cap:
            try:
                res = _b._arknights(at, trace=tr)
            except RuntimeError:
                res = None
        return res, tr, seen, cap
    rp, trp, seenp, capp = run_prts(page, D(2026, 9, 10, 12))
    prts_w = [m for m in capp.warnings() if "资料站的数据入口" in m]
    rp0, _, _, capp0 = run_prts(None, D(2026, 9, 10, 12))
    rp_n, _, _, _ = run_prts(page, D(2026, 9, 3, 21, 30))
    check("PRTS 503 page fallback + both-down WARNING + tomorrow notice",
          ([(b.name, b.chars) for b in rp[0] if b.start <= D(2026, 9, 10, 12) <= b.end],
           any(u.startswith(_b._PRTS_PAGE) for u in seenp), any("改读页面" in x for x in trp.sources),
           len(prts_w) == len(_b._AK_PAGES) and all("改读它的页面读到了" in m and not texts.plain(m.splitlines()[0]) for m in prts_w),
           rp0, [("接口和页面都取不到" in m) for m in capp0.warnings() if "PRTS" in m],
           rp_n[1], [g for g, _, _ in opening_tomorrow(D(2026, 9, 3, 21, 30), {"明日方舟": rp_n[1]})]),
          ([("石白深蓝之夜", ("结城理",))], True, True, True, None, [True] * len(_b._AK_PAGES),
           (D(2026, 9, 4, 12), "结城理「石白深蓝之夜」"), ["明日方舟"]))

    # ak_rarity no-negative-cache & unknown rarity on running / partial / future
    rc = []
    with rarity_seeded(_b):
        flk = lambda n: (_ for _ in ()).throw(OSError("t")) if (rc.append(n) or len(rc) == 1) else "|稀有度=5"  # noqa: E731
        r1, r2 = _b.ak_rarity("某六星", flk), _b.ak_rarity("某六星", flk)
    rnow = D(2026, 9, 10, 12)
    rcur = Banner("明日方舟", "某池", ("甲", "乙"), D(2026, 9, 1), D(2026, 9, 20))
    rsoon = Banner("明日方舟", "下一池", ("丙",), D(2026, 9, 11, 16), D(2026, 9, 25, 3, 59))
    er, _, _ = ak_offline(_b, rnow, [rcur])
    _, _, flr, txtr, capr = collect_offline(_b, rnow, [rcur])
    _, nxtr, flr2, _, _ = collect_offline(_b, rnow, [rcur, rsoon], rarity={"丙": 5})
    _, _, capf = ak_offline(_b, rnow, [Banner("明日方舟", "下一池", ("丙", "丁"), D(2026, 9, 20), D(2026, 10, 4))])
    check("rarity retry + unknown rarity running/partial/future",
          ((r1, r2, len(rc)), type(er).__name__, "甲、乙" in str(er), [f for f in flr if f.startswith("明日方舟")],
           block_of(txtr, "明日方舟") == "明日方舟\n· 卡池：没取到（原因已推群）", capr.warned_exc("甲、乙"), capr.warned_exc("稀有度"),
           [f for f in flr2 if f.startswith("明日方舟")], nxtr.get("明日方舟"), [(g, w) for g, _, w in opening_tomorrow(rnow, nxtr)],
           capf.warned("丙、丁"), capf.warned("稀有度")),
          ((-1, 5, 2), "RuntimeError", True, ["明日方舟"], True, 1, 1, ["明日方舟"],
           (D(2026, 9, 11, 16), "丙「下一池」"), [("明日方舟", "丙「下一池」")], 1, 1))

    # Official posts, PRTS 07:00/prefix fix, official fill, #221 dual bulletin, date-only opening day
    ak_g1 = ak_site(ak_lists(fxt("maint/ak_news.html", errors="replace")), {"1457": fxt("ak-post-1457.json")})
    c12: list[str] = []
    posts12 = _b.arknights_banner_posts(D(2026, 9, 12, 12), get=ak_site(
        ak_lists(fxt("ak_news_list_2026-09-12.txt")), {"1457": fxt("ak-post-1457.json"), "6247": fxt("ak-post-6247.json")}, c12))
    s1006 = ak_site_1006()
    row07 = Banner("明日方舟", "海渊巡游", ("克莱门莎",), D(2026, 10, 9, 7), D(2026, 10, 23, 3, 59))
    o07, t07, _ = ak_offline(_b, D(2026, 10, 8, 21, 45), [row07], s1006, {"克莱门莎": 5})
    orr, _, _ = ak_offline(_b, D(2026, 10, 8, 21, 45), [Banner("明日方舟", "旧池", ("克莱门莎",), D(2026, 1, 1, 16), D(2026, 1, 15, 3, 59))], s1006, {"克莱门莎": 5})
    opf, tpf, cpf = ak_offline(_b, D(2026, 10, 10, 12), [replace(row07, name="【限定寻访·夏季】海渊巡游")], s1006, {"克莱门莎": 5})
    ofl, tfl, cfl = ak_offline(_b, D(2026, 10, 10, 12), [], s1006)
    check("official posts / PRTS 07:00+prefix fix / official fill",
          (ak_next(D(2026, 9, 3), ak_g1), ak_next(D(2026, 9, 5), ak_g1),
           [(st.strftime("%m-%d"), po.strftime("%m-%d"), en.strftime("%m-%d %H:%M"), w) for st, w, po, en, _ in posts12],
           any("/bulletin/8588?" in u for u in c12), sorted({u for u in c12 if "/api/news" in u}),
           o07[1], "10-09 12:00" in t07.starts, orr[1],
           [(b.name, b.start) for b in opf[0] if b.chars == ("克莱门莎",)],
           "开始不同（PRTS 10-09 07:00 / 官网公告 10-09 12:00），已按官网公告补正 ✓" in " ".join(tpf.checks), cpf.warned("补进当期"),
           "· 当期：海渊巡游 · 克莱门莎 · 北京 10-23 03:59 结束" in render(ofl[0], D(2026, 10, 10, 12), {}, {}, tfl),
           any("补进当期 ✓" in c and "资料站" in c for c in tfl.checks), len(cfl.warned_msgs("海渊巡游")),
           [o[:3] for o in tfl.opens], [ak_offline(_b, w, [], s1006)[1].opens for w in (D(2026, 10, 9, 11), D(2026, 10, 23, 4))]),
          ((D(2026, 9, 4, 12), "结城理「石白深蓝之夜」"), None,
           [("09-04", "08-29", "09-18 03:59", "结城理「石白深蓝之夜」"), ("08-01", "07-25", "08-15 03:59", "予愿安洁莉娜、珊比「车辙与风的归所」")],
           False, [_b._AK_NEWS_API.format(cat="ACTIVITY", page=1), _b._AK_NEWS_API.format(cat="ACTIVITY", page=2)],
           (D(2026, 10, 9, 12), "克莱门莎「海渊巡游」"), True, None,
           [("【限定寻访·夏季】海渊巡游", D(2026, 10, 9, 12))], True, 0, True, True, 1, [["明日方舟", "海渊巡游", "克莱门莎"]], [[], []]))

    body_ok = "<p>一、全新SideStory「星星不愿入睡」</p><p>二、【惊奇幻想夜】限时寻访开启</p><p>活动时间：12月02日 12:00 - 12月16日 03:59</p><p>★★★★★★：莫菲丝（占6★出率的50%）</p>"
    web221 = ak_site({"ACTIVITY": [("4913", "[活动预告]SideStory「星星不愿入睡」限时活动即将开启", ts_cn(D(2026, 11, 27, 12)))]}, {"4913": body_ok})
    def dual(mode):
        def get(u):
            if u == _b._AK_GAME_LIST:
                return json.dumps({"code": 0, "data": {"list": [] if mode == "empty" else [
                    {"cid": "8204", "title": "【惊奇幻想夜】\\n限时寻访开启", "displayTime": "2026-12-02"},
                    {"cid": "0492", "title": "星星不愿入睡\\n活动即将开启", "displayTime": "2026-11-27"}]}}, ensure_ascii=False)
            if u == _b._AK_GAME_POST.format(cid="8204"):
                return json.dumps({"code": 0, "data": {"header": "", "content": "", "displayTime": "2026-12-02"}})
            if u == _b._AK_GAME_POST.format(cid="0492"):
                return json.dumps({"code": 0, "data": {"header": "SideStory「星星不愿入睡」", "content": body_ok if mode == "match" else body_ok.replace("莫菲丝", "其他干员"), "displayTime": "2026-11-27"}}, ensure_ascii=False)
            return web221(u)
        return get
    n221 = D(2026, 12, 2, 21, 42)
    om, tm, cm = ak_offline(_b, n221, [], dual("match"))
    _, tcf, _ = ak_offline(_b, n221, [], dual("conflict"))
    _, tem, cem = ak_offline(_b, n221, [], dual("empty"))
    g_pool = ak_site({"ACTIVITY": [("6262", "【以风雪为誓】限定寻访即将开启", ts_cn(D(2025, 10, 29, 12)))]},
                     {"6262": "<p>活动时间：11月1日版本更新后 - 11月15日03:59</p><p>★★★★★★：凛御银灰[限定] / 圣聆初雪</p>"})
    rd0, td0, _ = ak_offline(_b, D(2025, 11, 1, 12), [], g_pool, {"凛御银灰": 5, "圣聆初雪": 5})
    rd0b, td0b, _ = ak_offline(_b, D(2025, 11, 1, 18), [Banner("明日方舟", "【限定寻访·庆典】以风雪为誓", ("凛御银灰", "圣聆初雪"), D(2025, 11, 1, 16), D(2025, 11, 15, 3, 59))], g_pool, {"凛御银灰": 5, "圣聆初雪": 5})
    rd1, _, _ = ak_offline(_b, D(2025, 11, 2, 12), [], g_pool, {"凛御银灰": 5, "圣聆初雪": 5})
    check("#221 dual bulletin + date-only opening-day guard",
          ("· 当期：惊奇幻想夜 · 莫菲丝 · 北京 12-16 03:59 结束" in render(om[0], n221, {}, {}, tm),
           "明日方舟：官网公告=游戏公告 ✓" in tm.checks, cm.warned_msgs("惊奇幻想夜"), [c for c in tm.checks if "✗" in c],
           any("✗" in c for c in tcf.checks), any("资料站里没有在开的「惊奇幻想夜」" in c for c in tem.checks), len(cem.warned_msgs("惊奇幻想夜")),
           rd0[1], "· 下期：以风雪为誓 · 凛御银灰、圣聆初雪 · 北京 11-01 开 · 11-15 03:59 结束" in render(rd0[0], D(2025, 11, 1, 12), {"明日方舟": rd0[1]}, trace=td0),
           td0.withheld, opening_tomorrow(D(2025, 11, 1, 12), {"明日方舟": rd0[1]}),
           [b.name for b in rd0b[0] if _b.running(b, D(2025, 11, 1, 18))], rd0b[1], "· 下期：官方未公告" in render(rd0b[0], D(2025, 11, 1, 18), {}, trace=td0b),
           [(b.name, b.chars) for b in rd1[0] if _b.running(b, D(2025, 11, 2, 12))], rd1[1]),
          (True, True, [], [], True, True, 1, (D(2025, 11, 1), "凛御银灰、圣聆初雪「以风雪为誓」"), True, [], [],
           ["【限定寻访·庆典】以风雪为誓"], None, True, [("以风雪为誓", ("凛御银灰", "圣聆初雪"))], None))

    # comm_lead (#69 + Dec->Jan year rollover)
    clst = {"NEWS": [("7366", "《明日方舟》制作组通讯#69期", 1790326800)]}
    cbody = "<p>●SideStory「昨日海」限时活动将于10月上旬开启，该活动除包含全新活动关卡与剧情外，新干员和新时装以及相关主题家具也将伴随本次活动登场及上架。</p><p>●【明日方舟×国家图书馆】「恒远津梁」限时活动将于10月中旬开启，活动期间玩家登录签到可获得活动家具，联动系列时装、头像将同步上架贩售。</p>"
    gcomm, cnow = ak_site(clst, {"7366": cbody}), D(2026, 10, 1, 0, 30)
    ld = _b.arknights_comm_lead(cnow, get=gcomm)
    dlst = {"NEWS": [("9001", "《明日方舟》制作组通讯#99期", ts_cn(D(2026, 12, 20, 16)))]}
    db, jb = "<p>●SideStory「冬末雪原」限时活动将于12月下旬开启，新干员也将伴随本次活动登场。</p>", "<p>●SideStory「新年初雪」限时活动将于1月上旬开启，新干员也将伴随本次活动登场。</p>"
    gd, gj, gm, whyd = ak_site(dlst, {"9001": db}), ak_site(dlst, {"9001": jb}), ak_site(dlst, {"9001": db + jb}), []
    check("comm_lead #69 + Dec->Jan rollover",
          (ld[:3], "新干员" in ld[3] and "恒远津梁" not in ld[3],
           _b.arknights_comm_lead(cnow, get=ak_site(clst, {"7366": cbody.replace("新干员和", "")})),
           _b.arknights_comm_lead(D(2026, 10, 11), get=gcomm),
           _b.arknights_comm_lead(cnow, [(D(2026, 10, 8, 16), "x「y」", D(2026, 10, 3, 12), D(2026, 10, 22, 3, 59), "1")], get=gcomm),
           _b.arknights_comm_lead(cnow, opened=[D(2026, 9, 30, 16)], get=gcomm),
           _b.arknights_comm_lead(cnow, opened=[D(2026, 9, 18, 16)], get=gcomm)[0],
           _b.arknights_comm_lead(D(2026, 12, 25, 12), get=gd)[:2],
           _b.arknights_comm_lead(D(2027, 1, 2, 12), get=gd, why=whyd), bool(whyd and "12 月下旬已过" in whyd[-1]),
           _b.arknights_comm_lead(D(2026, 12, 28, 12), get=gj)[:2], _b.arknights_comm_lead(D(2027, 1, 5, 12), get=gj)[:2],
           _b.arknights_comm_lead(D(2027, 1, 11), get=gj), _b.arknights_comm_lead(D(2027, 1, 2, 12), get=gm)[:2]),
          (("昨日海", "10 月上旬", "7366"), True, None, None, None, None, "昨日海",
           ("冬末雪原", "12 月下旬"), None, True, ("新年初雪", "1 月上旬"), ("新年初雪", "1 月上旬"), None, ("新年初雪", "1 月上旬")))

    # History: 10 cids CMS==HTML, 2-banner post, PRTS merge, cache & legacy HTML cache, TZ=+8
    p_items = {n: fxj(f"ak-history-news-p{n}.json")["data"]["list"] for n in (1, 7, 28, 29, 39, 40)}
    meta = {it["cid"]: it for items in p_items.values() for it in items}
    cids = ("5101", "1455", "9681", "9605", "6262", "2830", "2021079658", "2021120792", "2019084798", "201905517")
    arts = {c: fxt(f"ak-history-{c}.html") for c in cids}
    arts.update({"1457": fxt("ak_banner_1457.html", errors="replace"), "6247": fxt("ak_banner_6247.html", errors="replace")})
    cms = {c: fxt(f"ak-post-{c}.json") for c in arts}
    want_h = {
        "5101": [("海渊巡游", ("克莱门莎",), D(2026, 10, 9, 12), D(2026, 10, 23, 3, 59), False, "")], "1455": [],
        "9681": [("石白深蓝之夜", ("结城理",), D(2026, 9, 4, 12), D(2026, 9, 18, 3, 59), False, "")],
        "9605": [("现实之上六百米", ("娜斯提",), D(2025, 12, 5, 12), D(2025, 12, 19, 3, 59), False, "")],
        "6262": [("以风雪为誓", ("凛御银灰", "圣聆初雪"), D(2025, 11, 1), D(2025, 11, 15, 3, 59), False, "版本更新后")],
        "2830": [("以风雪为誓", ("凛御银灰", "圣聆初雪"), D(2025, 11, 1), D(2025, 11, 15, 3, 59), False, "版本更新后")],
        "2021079658": [("盛夏新星", ("假日威龙陈", "水月"), D(2021, 8, 3, 16), D(2021, 8, 17, 3, 59), False, ""), ("不羁逆流", ("棘刺",), D(2021, 8, 26, 16), D(2021, 9, 9, 3, 59), True, "")],
        "2021120792": [("雪融之诺", ("灵知",), D(2021, 12, 21, 16), D(2022, 1, 4, 3, 59), False, "")],
        "2019084798": [("深夏的守夜人", ("黑",), D(2019, 8, 27, 16), D(2019, 9, 10, 3, 59), False, ""), ("久铸尘铁", ("赫拉格",), D(2019, 9, 10, 16), D(2019, 9, 24, 3, 59), False, "")],
        "201905517": [("银灰色的荣耀", ("银灰",), D(2019, 5, 23, 10), D(2019, 5, 30, 4), False, "")],
    }
    rd = lambda cid, txt: [(s.name, s.chars, s.start, s.end, s.rerun, s.start_note) for s in _b.parse_ak_post(meta[cid]["title"], txt, _b._ak_posted(meta[cid]["displayTime"]))]  # noqa: E731
    check("10 history cids CMS == HTML", all(rd(c, _b.ak_post_text(lambda u, c=c: cms[c], c)) == w and rd(c, _b._ak_article_text(arts[c])) == w for c, w in want_h.items()), True)
    g19 = ak_site({"ACTIVITY": sorted(((it["cid"], it["title"], it["displayTime"]) for it in p_items[39]), key=lambda it: -it[2])}, cms)
    order, post_g = [1, 7, 28, 29, 39, 40], ak_site({}, cms)
    hget = lambda u: fxt(f"ak-history-news-p{order[int(u.rsplit('=', 1)[-1]) - 1]}.json") if "/api/news" in u else post_g(u)  # noqa: E731
    hist = _b.arknights_history(get=hget, prts_rows=ak, max_pages=len(order))
    off = [h for h in hist if h.source != "PRTS"]
    by = {h.name: h for h in off}
    want_off = sorted({(s[0], s[2]) for c, secs in want_h.items() if c != "2830" for s in secs}, key=lambda x: x[1])
    sd, asked = tmpdir(), []
    cnt = lambda u: (asked.append(u), hget(u))[1]  # noqa: E731
    rows1, chg1 = _b.update_arknights_history(sd, cnt, ak, budget=1000, max_pages=len(order))
    n1 = sum(1 for u in asked if "/api/news" not in u)
    _b.update_arknights_history(sd, cnt, ak, budget=1000, max_pages=len(order))
    n_delta = sum(1 for u in asked if "/api/news" not in u) - n1
    sd2 = tmpdir()
    (sd2 / "banners").mkdir(parents=True)
    (sd2 / "banners" / "ak-posts.json").write_text(json.dumps({f"{_b._AK_NEWS}/{c}": _b._ak_article_text(h) for c, h in arts.items()}, ensure_ascii=False), encoding="utf-8")
    asked.clear()
    rows2, _ = _b.update_arknights_history(sd2, cnt, ak, budget=1000, max_pages=len(order))
    check("arknights_history merge / diffs / caching / legacy cache",
          (ak_next(D(2026, 10, 6, 12), s1006), ak_next(D(2019, 8, 22), g19), ak_next(D(2019, 9, 1), g19),
           [(h.name, h.start) for h in off] == want_off, by["以风雪为誓"].source.count("/news/"),
           [n for n, h in by.items() if "+ PRTS" not in h.source],
           by["现实之上六百米"].check, by["银灰色的荣耀"].check, [n for n, h in by.items() if h.rerun], len(hist) - len(off),
           [(h.name, h.start, h.end) for h in rows1] == [(h.name, h.start, h.end) for h in hist], chg1, n_delta,
           [(h.name, h.start, h.end) for h in rows2 if h.source != "PRTS"] == [(h.name, h.start, h.end) for h in off],
           sorted({u.split("/bulletin/")[1].split("?")[0] for u in asked if "/bulletin/" in u} & set(arts))),
          ((D(2026, 10, 9, 12), "克莱门莎「海渊巡游」"), (D(2019, 8, 27, 16), "黑「深夏的守夜人」"), (D(2019, 9, 10, 16), "赫拉格「久铸尘铁」"),
           True, 2, ["石白深蓝之夜", "海渊巡游"], "开始 官网 2025-12-05 12:00 / PRTS 2025-12-05 07:00",
           "结束 官网 2019-05-30 04:00 / PRTS 2019-05-30 03:59", ["不羁逆流"], 164 - (len(off) - 2), True, [], 0, True, []))
    if hasattr(time, "tzset"):
        sv_tz = os.environ.get("TZ"); os.environ["TZ"] = "Asia/Tokyo"; time.tzset()
        try:
            check("_ak_posted +8 under Tokyo TZ", _b._ak_posted(1790996400), D(2026, 10, 3, 11))
        finally:
            os.environ.pop("TZ", None) if sv_tz is None else os.environ.__setitem__("TZ", sv_tz)
            time.tzset()


# ------------------------------------------------------------ 3. WuWa live / teaser / maintenance / calendar OCR

def _part_wuwa_live_and_calendar():
    """WuWa wiki homepage, preview, teasers, maintenance, in-game fill/naming, and calendar OCR."""
    import ark_relay.features.banners as _b
    from ark_relay.core.desktop import Line
    from ark_relay.features.banners import Banner, Trace, parse_wuwa, parse_wuwa_preview, render

    home = fxj("wuwa_home.json")
    who = lambda e: {"1536353668409655296": "清宵", "1488852222116831232": "达妮娅"}.get(e, "")  # noqa: E731
    pools = parse_wuwa(home, who)
    tabs_of = lambda h: [t for m in h["data"]["contentJson"]["sideModules"] if "角色" in str(m.get("title")) for t in m["content"]["tabs"]]  # noqa: E731
    reshaped, moved, one_bad = (json.loads(json.dumps(home)) for _ in range(3))
    for t in tabs_of(reshaped):
        t["countDown"]["dateRange"] = ["2026/08/20 11:00", "2026/09/10 09:59"]
    for t in tabs_of(moved):
        t["countDown"] = {"range": t["countDown"]["dateRange"]}
    tabs_of(one_bad)[1]["countDown"]["dateRange"] = ["8月20日", "9月10日"]
    with cap_logs(_b.log) as cap_p:
        got_one = parse_wuwa(one_bad, who)
        w_one = cap_p.warned("予明日以谎言")
    check("parse_wuwa / preview / silent guards",
          ([b.name for b in pools], [b.chars for b in pools], pools[0].start, pools[0].end,
           all(b.chars == ("景燃",) for b in parse_wuwa(home, lambda e: fxj("wuwa_entry_jingran.json")["data"]["name"])),
           parse_wuwa_preview(fxt("wuwa_notice.html")), parse_wuwa_preview(""), parse_wuwa_preview("<p>无</p>"),
           raised(lambda: parse_wuwa(reshaped, who), ValueError), raised(lambda: parse_wuwa(moved, who), ValueError),
           [b.name for b in got_one], w_one),
          (["仙风玉影水天清", "予明日以谎言"], [("清宵",), ("达妮娅",)], D(2026, 8, 20, 11), D(2026, 9, 10, 9, 59, 59), True,
           [("清宵", "仙风玉影水天清"), ("景燃", "身赴三途")], [], [], "ValueError", "ValueError", ["仙风玉影水天清"], 1))

    # Teasers, maintenance, in-game notices 3.6/3.7, version eve, homepage error
    now12, eve = D(2026, 9, 12, 12), D(2026, 9, 29, 21, 49)
    cat_doc = fxj("wuwa_catalogue_2026-09-12.json")
    recs_cat = cat_doc["data"]["results"]["records"]
    site_arts, art5282 = fxj("wuwa_site_articles_2026-09-12.json"), fxt("wuwa_site_article_5282.json")
    mt = _b.wuwa_maintenance(site_arts, D(2026, 8, 15), get=lambda u: art5282 if u.endswith("/5282.json") else "{}")
    nb36 = _b.parse_wuwa_notice_banners(fxj("wuwa_notice_recommend_2026-09-12.json"))
    nb37 = _b.parse_wuwa_notice_banners(fxj("wuwa_notice_recommend_2026-10-01.json"))
    c36 = Banner("鸣潮", "身赴三途", ("景燃",), D(2026, 9, 10, 10), D(2026, 9, 29, 11, 59, 59))
    xin = Banner("鸣潮", "但愿长圆如此夜", ("心",), D(2026, 9, 30, 11), D(2026, 10, 22, 9, 59, 59))
    art37 = art5282.replace("2026年8月20日", "2026年9月30日").replace("3.6版本", "3.7版本")
    menu37 = json.dumps([{"articleId": 5400, "articleTitle": "《鸣潮》3.7版本更新维护预告", "articleType": 52, "startTime": "2026-09-23 11:00:00"}], ensure_ascii=False)
    txt37 = lambda u, *a, **k: menu37 if u == _b._WW_SITE_ARTICLES else (art37 if u.endswith("/5400.json") else offline(u))  # noqa: E731
    with patched(_b, _json=offline, _text=txt37):
        err_home = raised(lambda: _b._wuwa(D(2026, 9, 30), notes={}, trace=Trace.new()), OSError)
    notes_e, tr_e = {}, Trace.new()
    kuro_eve = lambda u, *a, **k: cat_doc if u.endswith("/wiki/core/catalogue/item/getPage") else ({} if u.endswith("/wiki/core/homepage/getPage") else offline(u))  # noqa: E731
    with patched(_b, _json=kuro_eve, _text=txt37, parse_wuwa=lambda h, f: [Banner("鸣潮", "当期", ("某人",), D(2026, 9, 10, 12), D(2026, 9, 30, 4))]), cap_logs(_b.log):
        _, nxt_e = _b._wuwa(eve, notes=notes_e, trace=tr_e)
    check("teased / maintenance / notices / homepage error / version eve",
          (_b.wuwa_teased(recs_cat, now12), "赞妮" in _b.wuwa_teased(recs_cat, D(2026, 5, 1)),
           any(n in _b.wuwa_teased(recs_cat, now12) for n in ("景燃", "绯雪", "莫宁")),
           (mt[0], mt[1].strftime("%m-%d %H:%M"), mt[2].strftime("%m-%d %H:%M")), _b.wuwa_maintenance(site_arts, now12, get=lambda u: art5282),
           _b.crosscheck("鸣潮", "库街区", c36, "游戏公告", next(x for x in nb36 if x.name == "身赴三途")),
           [(x.name, x.chars, x.start, x.start_note, x.end.strftime("%m-%d %H:%M")) for x in nb37],
           _b.crosscheck("鸣潮", "库街区", xin, "游戏公告", nb37[0]),
           "✗" in _b.crosscheck("鸣潮", "库街区", replace(xin, end=D(2026, 10, 23, 9, 59, 59)), "游戏公告", nb37[0]),
           err_home, nxt_e, notes_e.get("鸣潮"), any("3.7 维护 2026-09-30 04:00~2026-09-30 11:00" in x for x in tr_e.sources),
           tr_e.withheld, "· 下期：官方未公告 · 官方已预告下一版新角色：心、锁暝" in render([], eve, {}, notes_e, tr_e)),
          (["心", "锁暝"], False, False, ("3.6", "08-20 04:00", "08-20 11:00"), None, "鸣潮：库街区=游戏公告 ✓",
           [("但愿长圆如此夜", ("心",), None, "3.7版本更新后", "10-22 09:59")],
           "鸣潮：库街区=游戏公告 ✓（游戏公告开始写「3.7版本更新后」，只核了结束）", True,
           "OSError", None, "官方已预告下一版新角色：心、锁暝 · 3.7 版本更新维护 北京 09-30 04:00～11:00", True, [], True))

    # Official fill when wiki empty + nameless tab bulletin fallback
    n1005, now10 = fxj("ww-notice-2026-10-05.json"), D(2026, 10, 10, 12)
    tab = lambda nm, eid: {"name": nm, "countDown": {"dateRange": ["2026-09-30 11:00", "2026-10-22 09:59"]}, "imgs": [{"linkConfig": {"entryId": eid}}]}  # noqa: E731
    def run_fill(*tabs):
        hd = {"code": 200, "data": {"contentJson": {"sideModules": [{"title": "角色活动唤取", "content": {"tabs": list(tabs)}}]}}}
        js = lambda u, *a, **k: n1005 if u == _b._WW_NOTICE else (hd if u.endswith("/wiki/core/homepage/getPage") else ((_ for _ in ()).throw(http.client.IncompleteRead(b"")) if u.endswith("/getEntryDetail") else offline(u)))  # noqa: E731
        tr = Trace.new()
        with patched(_b, _json=js, _text=lambda u, *a, **k: "[]" if u == _b._WW_SITE_ARTICLES else offline(u), _pause=lambda _s: None), cap_logs(_b.log) as cap:
            got, nxt = _b._wuwa(now10, {}, tr, None, lambda p, q: {"data": {"list": []}}, lambda u, c: {})
        return got, nxt, tr, cap, render(got, now10, {"鸣潮": nxt} if nxt else {}, {}, tr)
    g1, nx1, tr1, cap1, o1 = run_fill()
    g2, _, tr2, cap2, _ = run_fill(tab("但愿长圆如此夜", 101))
    _, _, _, cap3, _ = run_fill(tab("但愿长圆如此夜", 101), tab("别的卡池", 102))
    check("wuwa official fill & nameless tab recovery",
          ("· 当期：但愿长圆如此夜 · 心 · 北京 10-22 09:59 结束" in o1, any("补进当期 ✓" in c and "库街区" in c for c in tr1.checks),
           len(cap1.warned_msgs("但愿长圆如此夜")), nx1[1], [(b.name, b.chars) for b in g2 if b.name == "但愿长圆如此夜"],
           len(cap2.warned_msgs("查不到名字")), [c for c in tr2.checks if "补进当期 ✓" in c], any("库街区=游戏公告" in c for c in tr2.checks),
           len(cap3.warned_msgs("102 查不到名字"))),
          (True, True, 1, "锁暝「余心所向九死未悔」", [("但愿长圆如此夜", ("心",))], 1, [], True, 1))

    # #283 regression: in-game notice "4.0版本更新后" during active 4.0 maintenance must NOT trigger false official_fill
    art40 = art5282.replace("2026年8月20日", "2026年12月22日").replace("3.6版本", "4.0版本")
    menu40 = json.dumps([{"articleId": 5929, "articleTitle": "《鸣潮》4.0版本更新维护预告", "articleType": 52, "startTime": "2026-12-18 11:00:00"}], ensure_ascii=False)
    n40 = {
        "game": [{"tabTitle": "「归于暮乡的旧痂」4.0版本内容说明", "content": "<p>全新角色</p><p>5星共鸣者「安娜」※可通过[沉溺猩红夜色]角色活动唤取获得。5星共鸣者「露希尔」※可通过[沙与泪的晨曲]角色活动唤取获得。</p><p>全新武器</p>"}],
        "recommend": [{"tabTitle": "[沉溺猩红夜色]角色活动唤取", "content": "<p>5星角色「安娜」✦活动时间✦4.0版本更新后 ~ 2027年1月14日09:59（服务器时间）</p>"}],
    }
    hd_old = {"code": 200, "data": {"contentJson": {"sideModules": [{"title": "角色活动唤取", "content": {"tabs": [
        {"name": "牵翎祈万声", "countDown": {"dateRange": ["2026-12-03 10:00", "2026-12-21 11:59"]}, "imgs": [{"linkConfig": {"entryId": "901"}}]},
    ]}}]}}}
    js40 = lambda u, *a, **k: n40 if u == _b._WW_NOTICE else (hd_old if u.endswith("/wiki/core/homepage/getPage") else ({"code": 200, "data": {"name": "旧角色"}} if u.endswith("/getEntryDetail") else ({"code": 200, "data": {"results": {"records": []}}} if u.endswith("/catalogue/item/getPage") else offline(u))))  # noqa: E731
    txt40 = lambda u, *a, **k: menu40 if u == _b._WW_SITE_ARTICLES else (art40 if u.endswith("/5929.json") else offline(u))  # noqa: E731
    tr_m1, tr_m2 = Trace.new(), Trace.new()
    with patched(_b, _json=js40, _text=txt40, _pause=lambda _s: None), cap_logs(_b.log) as cap_m1:
        gm1, nxm1 = _b._wuwa(D(2026, 12, 22, 9, 43), {}, tr_m1, None, lambda p, q: {"data": {"list": []}}, lambda u, c: {})
        out_m1 = render(gm1, D(2026, 12, 22, 9, 43), {"鸣潮": nxm1} if nxm1 else {}, {}, tr_m1)
    with patched(_b, _json=js40, _text=txt40, _pause=lambda _s: None), cap_logs(_b.log) as cap_m2:
        gm2, _nxm2 = _b._wuwa(D(2026, 12, 22, 11, 5), {}, tr_m2, None, lambda p, q: {"data": {"list": []}}, lambda u, c: {})
        out_m2 = render(gm2, D(2026, 12, 22, 11, 5), {}, {}, tr_m2)
    from ark_relay.features.wuwa import _wuwa_notice_start
    b40 = Banner("鸣潮", "沉溺猩红夜色", ("安娜",), None, D(2027, 1, 14, 9, 59, 59), "4.0版本更新后")
    check("wuwa #283 maintenance window gates version-update banner",
          (gm1, cap_m1.warned_msgs("补进当期"), nxm1, tr_m1.until.get("鸣潮"), tr_m1.withheld,
           "· 当期无新角色卡池" in out_m1 and "· 下期：沉溺猩红夜色 · 安娜 · 北京 12-22 11:00 开（版本更新维护 12-22 04:00～11:00 结束后开） · 01-14 09:59 结束" in out_m1,
           len(cap_m2.warned_msgs("沉溺猩红夜色")), "· 当期：沉溺猩红夜色 · 安娜 · 北京 01-14 09:59 结束" in out_m2,
           _wuwa_notice_start(b40, ("4.1", D(2027, 2, 1, 4), D(2027, 2, 1, 11)))),
          ([], [], (D(2026, 12, 22, 11, 0), "安娜「沉溺猩红夜色」"), D(2027, 1, 14, 9, 59, 59), [], True, 1, True, None))

    # Version activity calendar OCR + _wuwa_calendar_start (ok / no-OCR warning / skipped)
    cal_url = "https://aki-gm-resources-back.aki-game.com/notice/image/fYrvOmEkgCfEKFTy.png"
    cal_n = {"activity": [{"id": "50868", "tabTitle": "3.7版本活动日历", "startTimeMs": "1790712000000", "content": f'<p><img src="{cal_url}" width="1080" height="2159"></p>'},
                          {"id": "1", "tabTitle": "鸣潮丨周边预售", "content": '<img src="x.png">'}]}
    cal_ls, now_c = ocr("ww-3.7-calendar-ocr.json"), D(2026, 10, 1, 1, 30)
    sub_l = lambda txt: [Line(txt, o.x, o.y, o.w, o.h) if o.text == "余心所向九死未悔" else o for o in cal_ls]  # noqa: E731
    joined = [Line("9.30~10.22 10.22~11.11", 131, 172, 569, 22) if o.text.startswith("10.22~11.11") else o for o in cal_ls if not (o.y < 190 and o.text.startswith("9.30"))]
    cal_cases = [
        (cal_ls, "余心所向九死未悔", now_c, D(2026, 10, 22)),
        (sub_l("余心所问九死未悔"), "余心所向九死未悔", now_c, D(2026, 10, 22)),
        (sub_l("余心所向九悔"), "余心所向九死未悔", now_c, D(2026, 10, 22)),
        ([Line("余心所向九悔", 621, 200, 219, 34), Line("10．22一]I.11", 609, 172, 91, 22)], "余心所向九死未悔", now_c, D(2026, 10, 22)),
        ([Line("余心所向九悔", 621, 200, 219, 34), Line("]0．22", 609, 172, 91, 22)], "余心所向九死未悔", now_c, None),
        ([Line("余心所向九悔", 621, 200, 219, 34), Line("11.11", 609, 172, 91, 22)], "余心所向九死未悔", now_c, None),
        (joined, "余心所向九死未悔", now_c, D(2026, 10, 22)),
        (cal_ls, "身赴三途", now_c, None),
        ([Line("1.05~1.26", 10, 100, 90, 22), Line("某池", 20, 128, 100, 34)], "某池", D(2026, 12, 20), D(2027, 1, 5)),
        (ocr("ww-3.7-calendar-ocr-win-1x.json"), "余心所向九死未悔", D(2026, 10, 6), None),
        (ocr("ww-3.7-calendar-ocr-win-2x.json"), "余心所向九死未悔", D(2026, 10, 6), D(2026, 10, 22)),
    ]
    tr_c, notes_c, end_x = Trace.new(), {}, D(2026, 10, 22, 9, 59, 59)
    day_c = _b._wuwa_calendar_start(cal_n, "余心所向九死未悔", now_c, end_x, lambda u: cal_ls if u == cal_url else None, notes_c, tr_c)
    out_c = render([xin], now_c, {"鸣潮": (day_c, "锁暝「余心所向九死未悔」")}, notes_c, tr_c)
    with cap_logs(_b.log) as cap_c:
        tr_nc, notes_nc, tr_sk = Trace.new(), {}, Trace.new()
        day_nc = _b._wuwa_calendar_start(cal_n, "余心所向九死未悔", now_c, end_x, None, notes_nc, tr_nc)
        out_nc = render([xin], now_c, {"鸣潮": (day_nc, "锁暝「余心所向九死未悔」")}, notes_nc, tr_nc)
        w_nc = cap_c.warnings()
        cap_c.clear()
        day_sk = _b._wuwa_calendar_start(cal_n, "余心所向九死未悔", now_c, end_x, lambda u: (_ for _ in ()).throw(AssertionError("no read")), None, tr_sk)
        w_sk = cap_c.warnings()
    check("calendar image + 11 OCR cases + _wuwa_calendar_start",
          (_b.wuwa_calendar_image(cal_n), _b.wuwa_calendar_image({"activity": []}),
           [_b.parse_wuwa_calendar(ls, p, at) for ls, p, at, _ in cal_cases] == [w for *_, w in cal_cases],
           day_c, any("id=50868" in x and cal_url in x for x in tr_c.sources), any("版本日历" in c and c.endswith("✓") for c in tr_c.checks),
           "· 下期：余心所向九死未悔 · 锁暝 · 10-22 开始（官方 3.7 版本活动日历）" in out_c and "00:00" not in out_c and not tr_c.withheld,
           "10-22 开始（官方 3.7 版本活动日历）" in render([xin], D(2026, 10, 22, 5), {"鸣潮": (day_c, "锁暝「余心所向九死未悔」")}, notes_c),
           "· 下期：余心所向九死未悔 · 锁暝 · 时间见官方活动日历" in out_nc and "未能读取" not in out_nc and "官方未公布" not in out_nc,
           any("这条公告只有图，没读到字" in m for m in w_nc),
           day_sk, w_sk, any("另一来源已给出" in s for s in tr_sk.sources) and not any("官方公告为图片" in s for s in tr_sk.sources)),
          (("3.7", "50868", cal_url), None, True, D(2026, 10, 22), True, True, True, True, True, True, None, [], True))

    # Version preview (库街区 eventType=2 「版本前瞻」) bridges the gap before maintenance notice arrives
    ev_prev = [
        {"postId": "1577659770143674368", "publishTime": int(D(2026, 12, 4, 12, tzinfo=_b.SERVER_TZ).timestamp() * 1000),
         "postTitle": "《鸣潮：永明的烬焰》年度篇章启幕，4.0版本前瞻通讯预告"},
        {"postId": "1580965852647227392", "publishTime": int(D(2026, 12, 11, 22, tzinfo=_b.SERVER_TZ).timestamp() * 1000),
         "postTitle": "《鸣潮》版本前瞻 | 4.0版本内容前瞻"},
        {"postId": "1568225829320335360", "publishTime": int(D(2026, 11, 6, 20, 55, tzinfo=_b.SERVER_TZ).timestamp() * 1000),
         "postTitle": "《鸣潮》版本前瞻 | 3.8版本内容前瞻"},
    ]
    det_prev = {
        "1577659770143674368": {"postContent": [{"contentType": 1, "content": "4.0版本前瞻通讯将于2026年12月11日19:00正式播出。"}]},
        "1580965852647227392": {"postContent": [
            {"contentType": 1, "content": "《鸣潮》版本前瞻 | 4.0版本「归于暮乡的旧痂」12月22日即将更新"},
            {"contentType": 2, "url": "https://prod-alicdn-community.kurobbs.com/forum/p4.png", "imgWidth": 1080, "imgHeight": 10136},
        ]},
        "1568225829320335360": {"postContent": [{"contentType": 1, "content": "《鸣潮》版本前瞻 | 3.8版本「旧梦凋零的百合」11月12日即将更新"}]},
    }
    ev_ny = [{"postId": "999", "publishTime": int(D(2026, 12, 25, 20, tzinfo=_b.SERVER_TZ).timestamp() * 1000),
              "postTitle": "《鸣潮》版本前瞻 | 4.1版本内容前瞻"}]
    det_ny = {"999": {"postContent": [{"contentType": 1, "content": "4.1版本「跨年测试」1月15日即将更新"}]}}
    now40 = D(2026, 12, 12, 22, 0)
    p40 = _b.wuwa_version_preview(ev_prev, lambda pid: det_prev[pid], now40, cur_ver=(3, 8))
    p_same = _b.wuwa_version_preview(ev_prev, lambda pid: det_prev[pid], now40, cur_ver=(4, 0))
    p_past = _b.wuwa_version_preview(ev_prev, lambda pid: det_prev[pid], D(2026, 12, 23, 0, 0), cur_ver=(3, 8))
    p_ny = _b.wuwa_version_preview(ev_ny, lambda pid: det_ny[pid], D(2026, 12, 26, 12, 0), cur_ver=(4, 0))
    # Real OCR coordinates from official 4.0 & 3.8 preview posters
    from ark_relay.core.desktop import Line as _Line
    p40_lines = [
        _Line("全新角色", 495, 210, 220, 66), _Line("PHEREISEG RCTLT", 483, 305, 214, 57),
        _Line("安娜", 305, 1365, 55, 30), _Line("驚希尔", 825, 1365, 90, 35),
        _Line("角色活动喚取预告", 385, 1555, 435, 60), _Line("第一阶段", 525, 1814, 150, 46),
        _Line("沉溺猩红夜色", 150, 2525, 165, 30), _Line("飞星自春天启航", 510, 2525, 190, 30), _Line("纵使星光于无穷远", 855, 2525, 220, 30),
        _Line("第二阶段", 525, 2659, 150, 42),
        _Line("沙与泪的晨曲", 150, 3359, 165, 36), _Line("仙风玉影水天清", 500, 3365, 200, 30), _Line("予明日以谎言", 885, 3365, 165, 31),
        _Line("全新武器", 490, 3555, 220, 60),
    ]
    p38_lines = [
        _Line("全新角色", 413, 201, 254, 112), _Line("莉莉", 839, 594, 85, 55),
        _Line("角色活动唤取预告", 291, 1473, 497, 57), _Line("“·第一期艹", 410, 1597, 260, 33),
        _Line("盛放于昨日梦土的花朵", 102, 2282, 230, 22), _Line("符文烁醒之刻", 474, 2282, 137, 22), _Line("倦客不知身近远", 785, 2282, 162, 22),
        _Line("“第二期艹", 410, 2381, 260, 33), _Line("牵翎祈万声", 160, 3066, 114, 22), _Line("全新武器", 417, 3310, 246, 57),
    ]
    # 实机 Windows.Media.Ocr 真实样本：含装饰笔触误识「二、」「4刀」「4丿」与「顸告」错字
    p40_winocr = [
        _Line("4刀", 308, 166, 49, 33), _Line("全新角色", 446, 193, 189, 45), _Line("二、", 624, 289, 40, 25),
        _Line("安娜", 275, 1228, 46, 22), _Line("露希尔", 747, 1228, 70, 22),
        _Line("4，0丿角色活动唤取顸告", 201, 1344, 531, 143), _Line("第一阶段", 474, 1622, 130, 56),
        _Line("飞星自春天启航", 454, 2256, 170, 56), _Line("沉溺猩红夜色", 137, 2259, 146, 51),
        _Line("第二阶段", 474, 2379, 130, 56), _Line("纵使星光于无穷远", 771, 2254, 194, 62),
        _Line("沙与泪的晨曲", 140, 3031, 141, 22), _Line("4丿", 308, 3177, 76, 41),
        _Line("仙风玉影水天清", 456, 3031, 167, 22), _Line("全新武器", 446, 3204, 189, 45), _Line("予明日以谎言", 798, 3031, 142, 22),
    ]
    cat40 = {"code": 200, "data": {"results": {"records": [
        {"name": "安娜", "content": {"showTeaserIcon": True, "showTeaserIconNum": 2, "teaserDateRange": ["2026-12-01 00:00:00", "2026-12-30 00:00:00"]}},
        {"name": "露希尔", "content": {"showTeaserIcon": True, "showTeaserIconNum": 2, "teaserDateRange": ["2026-12-01 00:00:00", "2026-12-30 00:00:00"]}},
    ]}}}
    n38 = {"game": [{"tabTitle": "「旧梦凋零的百合」\n3.8版本内容说明", "content": "✦全新角色✦ 5星共鸣者「莉莉」※可通过[盛放于昨日梦土的花朵]角色活动唤取获得。✦全新武器✦"}], "recommend": []}
    kuro40 = lambda p, q: {"code": 200, "data": {"list": ev_prev}} if "findEventList" in p else {"code": 200, "data": {"postDetail": det_prev[q["postId"]]}}  # noqa: E731
    js40 = lambda u, *a, **k: n38 if u == _b._WW_NOTICE else (cat40 if u.endswith("/wiki/core/catalogue/item/getPage") else ({} if u.endswith("/wiki/core/homepage/getPage") else offline(u)))  # noqa: E731
    notes40, tr40 = {}, Trace.new()
    with patched(_b, _json=js40, _text=lambda u, *a, **k: "[]" if u == _b._WW_SITE_ARTICLES else offline(u), parse_wuwa=lambda h, f: []):
        got40, nxt40 = _b._wuwa(now40, notes=notes40, trace=tr40, read_image=lambda u: p40_lines if "p4.png" in u else [], kuro_get=kuro40)
    out40 = render(got40, now40, {"鸣潮": nxt40} if nxt40 else {}, notes40, tr40)
    ni40 = _b.notice_item("鸣潮", nxt40[0], nxt40[1], {}, notes40) if nxt40 and nxt40[0] else None
    notes40_noimg, tr40_noimg = {}, Trace.new()
    with patched(_b, _json=js40, _text=lambda u, *a, **k: "[]" if u == _b._WW_SITE_ARTICLES else offline(u), parse_wuwa=lambda h, f: []):
        _, nxt40_noimg = _b._wuwa(now40, notes=notes40_noimg, trace=tr40_noimg, read_image=None, kuro_get=kuro40)
    check("wuwa_version_preview + poster OCR (4.0/3.8 + winocr noise + guards + Dec->Jan + _wuwa/render/notice_item)",
          (p40[:2] if p40 else None, p_same, p_past, p_ny[:2] if p_ny else None,
           _b.parse_wuwa_preview_poster(p40_lines, teased=["安娜", "露希尔"]),
           _b.parse_wuwa_preview_poster(p40_winocr, teased=["安娜", "露希尔"]),
           _b.parse_wuwa_preview_poster(p40_winocr, teased=None),
           _b.parse_wuwa_preview_poster(p38_lines, teased=["莉莉"]),
           nxt40, tr40.withheld,
           "· 下期：沉溺猩红夜色 · 安娜 · 12-22 开始（官方 4.0 版本前瞻 · 第二期：沙与泪的晨曲 · 露希尔）" in out40,
           ni40["pool"] if ni40 else "", ni40["up"] if ni40 else [], ni40["start_has_clock"] if ni40 else True,
           nxt40_noimg),
          (("4.0", D(2026, 12, 22)), None, None, ("4.1", D(2027, 1, 15)),
           [("安娜", "沉溺猩红夜色"), ("露希尔", "沙与泪的晨曲")],
           [("安娜", "沉溺猩红夜色"), ("露希尔", "沙与泪的晨曲")],
           [("安娜", "沉溺猩红夜色"), ("露希尔", "沙与泪的晨曲")],
           [("莉莉", "盛放于昨日梦土的花朵")],
           (D(2026, 12, 22), "安娜「沉溺猩红夜色」"), [], True,
           "沉溺猩红夜色", ["安娜"], False,
           (D(2026, 12, 22), "4.0版本第一期")))


# ------------------------------------------------------------ 4. WuWa posters / 3-door Bili / gacha / history

def _part_wuwa_posters_bili_and_history():
    """WuWa poster OCR/strips, 3-door waterfall (Kuro->Site->Bili opus/WBI), gacha notice, history."""
    from PIL import Image
    from _fakes import Pushes
    import ark_relay.features.banners as _b
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.desktop import Line
    from ark_relay.features import errwatch, wuwa
    from ark_relay.features.banners import Banner, Trace, render

    now, now38 = D(2026, 10, 1, 2, 30), D(2026, 11, 20, 12)
    span37, span36, span38 = (D(2026, 10, 22, 10), D(2026, 11, 11, 11, 59)), (D(2026, 9, 10, 10), D(2026, 9, 29, 11, 59)), (D(2026, 12, 3, 10), D(2026, 12, 24, 11, 59))
    span40 = (D(2027, 1, 14, 10), D(2027, 2, 1, 11, 59))
    win40 = [
        Line("：第二阶段角色/武器活动唤取．", 260, 8223, 541, 37),
        Line("2027年1月14日10：00、2027年2月1日11：59（服务器时间）", 195, 8282, 673, 25),
        Line("角色活动唤取", 658, 8415, 208, 37),
        Line("．露希尔", 145, 8946, 75, 24),
    ]
    win40_shop = [
        Line("2027年1月14日10：00、2027年2月1日11：59（服务器时间）", 195, 1874, 673, 25),
        Line("「酣眠喵喵」露希尔饰品", 344, 6222, 361, 54),
    ]
    events, lines = fxj("ww-news-events.json")["data"]["list"], ocr("ww-3.7-news-3-ocr.json")
    win37, win36 = ocr("ww-3.7-news-4-winocr.json"), ocr("ww-3.6-news-4-winocr.json")
    garbled = [Line("余心所向九死未啊角色活动典取", o.x, o.y, o.w, o.h) if o.text == "余心所向九死未悔" else o for o in lines]
    split = [x for o in lines for x in ([Line("2026年10月22日10:00", o.x, o.y, 250, o.h), Line("～ 2026年11月11日11:59（服务器时间）", o.x + 260, o.y + 2, 290, o.h)] if o.text.startswith("2026年10月22日10:00") else [o])]
    alone = [x for o in lines for x in ([Line("2026年10月22日10:00～2026年11月11日11:59", o.x, o.y, 450, o.h), Line("（服务器时间）", o.x + 20, o.y + 30, 150, o.h)] if o.text.startswith("2026年10月22日10:00") else [o])]
    p_cases = [
        (lines, "余心所向九死未悔", "锁暝", span37), (lines, "显影于明日", "洛瑟菈", span37), (lines, "但愿长圆如此夜", "心", None),
        (garbled, "余心所向九死未悔", "", span37), (split, "余心所向九死未悔", "", span37), (alone, "余心所向九死未悔", "", span37),
        (lines, "身赴三途", "", None), (win37, "余心所向九死未悔", "锁暝", span37), (win37, "但愿长圆如此夜", "心", None),
        (win36, "身赴三途", "景燃", span36), (win36, "雪色所映千般未来", "绯雪", span36), (win36, "纵使星光于无穷远", "莫宁", span36),
        (win36, "仙风玉影水天清", "清宵", None), (win36, "予明日以谎言", "达妮娅", None),
        (win40, "沙与泪的晨曲", "露希尔", span40), (win40_shop, "沙与泪的晨曲", "露希尔", None),
        ([Line("2027年1月14日10：00、2027年2月1日11：59（服务器时间）", 195, 8282, 673, 25), Line("露希尓UP!R", 158, 8946, 128, 30)], "沙与泪的晨曲", "露希尔", span40),
    ]
    # 跨图结构化根治回归：即使卡池长图上的艺术字池名漏识、二字角色名被 OCR 误识为「清舀UP!R」，凭首张总览图日历列（沙与泪的晨曲 / 仙风玉影水天清 + 2027·01·14）+ 第二张『第二阶段角色/武器活动唤取』结构化标题也能精准定位，且绝不误配他版池名或把「安可」误配成「安娜」
    ov40_card1 = [
        Line("沙与泪的晨曲", 1270, 510, 257, 41),
        Line("仙风玉影水天清", 1270, 560, 257, 41),
        Line("2027·01·14", 1238, 340, 138, 24),
        Line("1月14日后开放", 1275, 2515, 185, 21),
    ]
    ov40_card2_blind = [
        Line("：第二阶段角色/武器活动唤取．", 260, 8223, 541, 37),
        Line("2027年1月14日10：00、2027年2月1日11：59（服务器时间）", 195, 8282, 673, 25),
        Line("清舀UP!R", 158, 10031, 108, 30),
    ]
    tr_ov = Trace.new()
    fake_post_ov = lambda *a, **k: ("https://www.kurobbs.com/mc/post/1", "4.0版本资讯", [("https://kuro/1.jpg", 1000, 4000), ("https://kuro/2.jpg", 1000, 20000)])
    no_bili_ov = lambda u, c: {"code": 0, "data": {"items": [], "has_more": False, "offset": ""}}
    rd_ov = lambda u: ov40_card1 if u.endswith("1.jpg") else ov40_card2_blind
    with patched(_b, _kuro_poster=fake_post_ov):
        assert wuwa._wuwa_poster_span("4.0", "沙与泪的晨曲", "露希尔", D(2026, 12, 23, 12), rd_ov, tr_ov, bili=no_bili_ov, site=False) == span40
        assert wuwa._wuwa_poster_span("4.0", "仙风玉影水天清", "清宵", D(2026, 12, 23, 12), rd_ov, Trace.new(), bili=no_bili_ov, site=False) == span40
        assert wuwa._wuwa_poster_span("4.0", "身赴三途", "景燃", D(2026, 12, 23, 12), rd_ov, Trace.new(), bili=no_bili_ov, site=False) is None
    sc, pl = _b.strip_plan(733, 10000)
    buf, seen_sz = io.BytesIO(), []
    Image.new("RGB", (733, 3000), "white").save(buf, format="PNG")
    def fake_strip(png, i):
        w, h = Image.open(io.BytesIO(png)).size
        seen_sz.append((w, h))
        return [Line(f"s{i}", 10, 200, 100, 20), Line(f"e{i}", 10, h - 60, 100, 20)]
    check("wuwa_news_post + 14 poster OCR cases + strip_plan + ocr_strips",
          (_b.wuwa_news_post(events, "3.7", now)[:2], _b.wuwa_news_post(events, "3.8", now), _b.wuwa_news_post(events, "3.7", D(2026, 9, 28, 17)),
           [_b.parse_wuwa_poster(ls, p, c) for ls, p, c, _ in p_cases] == [w for *_, w in p_cases],
           (round(733 * sc), all(round(h * sc) <= 2000 for _, h in pl), pl[0], pl[-1][0] + pl[-1][1]),
           _b.strip_plan(1080, 2159), _b.strip_plan(2400, 4400), (_b.strip_plan(1080, 14717)[0], len(_b.strip_plan(1080, 14717)[1]) > 5),
           [(x.text, x.y) for x in _b.ocr_strips(buf.getvalue(), fake_strip)], seen_sz[0],
           _b.ocr_strips(buf.getvalue(), lambda p, i: None if i == 1 else [])),
          (("1551271800597471232", "《鸣潮》版本资讯 | 3.7版本「镜锁妄世，心照红尘」"), None, None, True,
           (1000, True, (0, 1400), 10000), (2.0, [(0, 2159)]), (1.0, [(0, 4400)]), (1.0, True),
           [("s0", 147), ("s1", 1347), ("s2", 2547), ("e2", 2956)], (1000, round(1400 * 1000 / 733)), None))

    # Door #2 Site post & _site_images
    lines38 = [Line("2026年12月3日10:00~2026年12月24日11:59（服务器时间）", 10, 100, 400, 20), Line("「星辉漫落之时」角色活动唤取", 10, 140, 260, 20)]
    menu51 = [{"articleId": 5748, "articleType": 51, "articleTitle": "《鸣潮》版本资讯 | 3.8版本「旧梦凋零的百合」", "startTime": "2026-11-08 18:00:00"}]
    menu52 = [{"articleId": 5324, "articleType": 52, "articleTitle": "《鸣潮》版本资讯 | 3.6版本更新内容说明", "startTime": "2026-08-18 18:00:00"}]
    s_html = ('<p><img src="http://media-cdn-mingchao.kurogame.com/cover.png" width="720" height="1111"/></p>'
              '<p><img src="https://media-cdn-mingchao.kurogame.com/long-banner.png" width="720" height="9247"/></p>'
              '<p><img src="https://media-cdn-mingchao.kurogame.com/no-dims.png"/></p>')
    check("wuwa_site_post & _site_images allowlist/dedup",
          (wuwa.wuwa_site_post(menu51, "3.8", now38)[0], wuwa.wuwa_site_post(menu52, "3.6", now38)[0],
           wuwa.wuwa_site_post([{"articleId": 9999, "articleType": 51, "articleTitle": "13.8版本资讯", "startTime": "2026-11-08 18:00:00"}], "3.8", now38),
           wuwa._site_images(s_html),
           wuwa._site_images('<img src="//media-cdn-mingchao.kurogame.com/a.png"><img src="https://media-cdn-mingchao.kurogame.com/a.png"><img src="HTTP://media-cdn-mingchao.kurogame.com/b.png" width="1920" height="1080">'),
           wuwa._site_images('<img src="https://raw.githubusercontent.com/x/l.png" width="10" height="100"><img src="https://cdn.jsdelivr.net/gh/x/p.png" width="10" height="100"><img src="https://mirror.ghproxy.com/https://a/b.png" width="10" height="100"><img src="https://media-cdn-mingchao.kurogame.com/ok.png" width="10" height="100">')),
          ("5748", "5324", None,
           [("https://media-cdn-mingchao.kurogame.com/cover.png", 720, 1111), ("https://media-cdn-mingchao.kurogame.com/long-banner.png", 720, 9247), ("https://media-cdn-mingchao.kurogame.com/no-dims.png", 1, 3)],
           [("https://media-cdn-mingchao.kurogame.com/a.png", 1, 3), ("https://media-cdn-mingchao.kurogame.com/b.png", 1920, 1080)],
           [("https://media-cdn-mingchao.kurogame.com/ok.png", 10, 100)]))

    # 3-Door Waterfall + errwatch push + Bili opus/WBI paging/early-stop/pinned + gacha notices + first-half end
    post37, feed = fxj("ww-3.7-news-post.json"), fxj("ww-bili-feed.json")
    img3 = "https://prod-alicdn-community.kurobbs.com/forum/539302b44e6e4c118735142822df9fe120260921.jpg"
    bili3 = "https://i0.hdslb.com/bfs/new_dyn/e1826ff7fe229d2f29d8a715a4ee4eee1955897084.jpg"
    no_post = [e for e in events if "版本资讯" not in str(e.get("postTitle") or "")]
    ended = {"code": 0, "data": dict(feed["data"], items=[i for i in feed["data"]["items"] if not _b.wuwa_bili_post([i], "3.7", now)], has_more=False, offset="")}
    kuro_ok = lambda p, d: {"data": {"list": events}} if "findEventList" in p else post37  # noqa: E731
    no_bili = lambda u, c: (_ for _ in ()).throw(AssertionError("Bili forbidden"))  # noqa: E731

    with patched(_b, _pause=lambda _s: None):
        ai, af, an, ocr_s = [], [], [], []
        tr_k, tr_s, tr_op = Trace.new(), Trace.new(), Trace.new()
        gk = _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", now, lambda u: (ai.append(u), lines if u == img3 else [])[1], tr_k, kuro_ok, no_bili)
        g_flk = _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", now, lambda u: (_ for _ in ()).throw(OSError("t")) if (af.append(u) or len(af) == 1) else (lines if u == img3 else []), Trace.new(), kuro_ok, no_bili)
        g_ocr0 = _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", now, lambda u: an.append(u), Trace.new(), kuro_ok, no_bili)
        with cap_logs(_b.log):
            gs = _b._wuwa_poster_span("3.8", "星辉漫落之时", "千咲", now38, lambda u: (ocr_s.append(u), lines38 if "long-banner.png" in u else [])[1],
                                      tr_s, lambda p, d: (_ for _ in ()).throw(OSError("kuro timeout")), no_bili,
                                      site=lambda u: json.dumps(menu51 if "ArticleMenu.json" in u else {"articleContent": s_html}, ensure_ascii=False))
        opus_ck, spi_n, wbi_hit = [], [0], [False]
        def bili_opus(u, c):
            if "finger/spi" in u:
                spi_n[0] += 1; return {"code": 0, "data": {"b_3": f"B3_{spi_n[0]}", "b_4": f"B4_{spi_n[0]}"}}
            if "/nav" in u or ("feed/space" in u and "opus/feed/space" not in u):
                wbi_hit[0] = True; raise AssertionError("WBI forbidden")
            if "opus/feed/space" in u:
                opus_ck.append(c)
                return {"code": 0, "data": {"items": [], "has_more": False, "offset": ""}} if len(opus_ck) == 1 else {"code": 0, "data": {"has_more": False, "offset": "", "items": [{"opus_id": "889900", "content": "《鸣潮》版本资讯 | 3.8版本"}]}}
            return {"code": 0, "data": {"item": {"id_str": "889900", "modules": {"module_author": {"pub_ts": int(D(2026, 11, 10, 11).timestamp())},
                "module_dynamic": {"major": {"opus": {"summary": {"text": "《鸣潮》版本资讯 | 3.8版本\n详情"}, "pics": [{"url": "https://i0.hdslb.com/opus-long.jpg", "width": 1080, "height": 5000}]}}}}}}}
        gop = _b._wuwa_poster_span("3.8", "星辉漫落之时", "千咲", now38, lambda u: lines38 if "opus-long.jpg" in u else [],
                                   tr_op, lambda p, d: {"data": {"list": []}}, bili_opus, site=lambda u: "[]")
        check("3-door waterfall: Door 1 Kuro / Door 2 Site / Door 3 Bili opus retry",
              (gk, len(ai), any("1551271800597471232" in x and "第 4 张图" in x for x in tr_k.sources), {"10-22 10:00", "11-11 11:59"} <= tr_k.starts | tr_k.ends,
               g_flk, (g_ocr0, len(an)), _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", now, None, Trace.new(), kuro_ok, no_bili),
               gs, ocr_s, any("鸣潮｜版本资讯门｜鸣潮官网｜给出了" in s for s in tr_s.sources),
               gop, wbi_hit[0], len(opus_ck), len(set(opus_ck)), spi_n[0] >= 2, [s.split("｜")[2] for s in tr_op.sources if "｜版本资讯门｜" in s]),
              (span37, 3, True, True, span37, (None, 1), None, span38, ["https://media-cdn-mingchao.kurogame.com/long-banner.png"], True,
               span38, False, 2, 2, True, ["库街区", "鸣潮官网", "B 站"]))

        # errwatch integration on Kuro miss (INFO) vs Kuro error (WARNING + group push) vs both missing
        st_ew, pushes, ba, tr_b, tr_err = tmpdir("ew-"), Pushes(), [], Trace.new(), Trace.new()
        watch = errwatch.ErrorKindAlert(pushes, state_dir=st_ew, known={}, pace=0, retry=(0.05,))
        _b.log.addHandler(watch)
        try:
            with cap_logs(_b.log) as cm:
                gb1 = _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", now, lambda u: lines if u == bili3 else [], tr_b, lambda p, d: {"code": 200, "data": {"list": no_post}}, bili_stub(feed, ba))
                wm, im = cm.warnings(), any(r.levelno == logging.INFO and "库街区官方资讯里没找到 3.7 版本资讯帖" in r.getMessage() for r in cm.recs)
                cm.clear(); pushes.sent.clear()
                gb2 = _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", now, lambda u: lines if u == bili3 else [], tr_err, lambda p, d: {"code": 220, "msg": "系统繁忙", "data": None}, bili_stub(feed))
                we = cm.warnings()
                end_t = time.time() + 2.0
                while time.time() < end_t and (watch.pending() or not pushes.sent):
                    time.sleep(0.01)
                dew = errwatch.daily_section(st_ew, D.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
                cm.clear()
                gn = _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", now, lambda u: lines if u == bili3 else [], Trace.new(), lambda p, d: {"code": 200, "data": {"list": no_post}}, bili_stub(ended))
                wn = cm.warnings()
        finally:
            _b.log.removeHandler(watch); watch.close()
        check("Kuro miss=INFO / Kuro err=WARNING+group / both miss=plain WARNING",
              (gb1, wm, im, any("w_rid=" in u and "host_mid=1955897084" in u for u in ba),
               any("opus/1253061864718336024" in x and "第 3 张图" in x for x in tr_b.sources),
               gb2, [("哔哩哔哩那一帖给出了" in m and "库街区取不到" in m and not texts.plain(m)) for m in we],
               bool(pushes.sent), "已报群" in dew and "只进日报" not in dew, [p.split("｜")[3].split(":")[0] for p in tr_err.problems],
               gn, len(wn) == 1 and "库街区没有这一帖" in wn[0] and "哔哩哔哩没有这一帖" in wn[0] and not texts.plain(wn[0])),
              (span37, [], True, True, True, span37, [True], True, True, ["KuroListProblem"], None, True))

        # Bilibili WBI signing, 3-page feed, risk-control retry, errors, early-stop, pinned post
        fx_bf = fxj("ww-bili-feed-2026-10-05.json")
        pgs, emp, uns, nav = [p["response"] for p in fx_bf["pages"]], fx_bf["empty"]["response"], fx_bf["unsigned"]["response"], fx_bf["nav"]["response"]
        by_off, b_post, ticks = {"": pgs[0], pgs[0]["data"]["offset"]: pgs[1], pgs[1]["data"]["offset"]: pgs[2]}, "https://www.bilibili.com/opus/1253061864718336024", iter(range(1759600000, 1759700000, 7))
        def run_bf(fn, ver="3.7", at=D(2026, 10, 5, 12)):
            a = {"spi": 0, "feed": [], "opus": []}
            def g(u, c):
                if "finger/spi" in u: a["spi"] += 1; return {"code": 0, "data": {"b_3": f"B3-{a['spi']}", "b_4": "B4=="}}
                if "/nav" in u: return nav
                q = dict(urllib.parse.parse_qsl(u.split("?", 1)[1], keep_blank_values=True))
                if "opus/feed/space" in u: a["opus"].append((q, c)); return emp
                a["feed"].append((q, c)); return fn(len(a["feed"]), q["offset"])
            try:
                return _b._bili_poster(ver, at, g, lambda s: None, lambda: next(ticks)), None, a
            except _b.BiliFeedProblem as e:
                return None, str(e), a
        gp3, _, ap3 = run_bf(lambda n, o: by_off[o])
        grc, _, arc = run_bf(lambda n, o: emp if n <= 2 else by_off[o])
        _, eemp, aemp = run_bf(lambda n, o: emp)
        _, e352, _ = run_bf(lambda n, o: uns)
        _, eshp, _ = run_bf(lambda n, o: dict(pgs[0], data=dict(pgs[0]["data"], items=[{k: v for k, v in it.items() if k != "modules"} for it in pgs[0]["data"]["items"]])))
        dp = [pgs[0], pgs[0], pgs[0], pgs[1], pgs[2]]
        gdp, _, adp = run_bf(lambda n, o: dp[n - 1])
        gold, _, aold = run_bf(lambda n, o: by_off[o], "3.8", D(2026, 12, 1, 12))
        gend, _, aend = run_bf(lambda n, o: dict(pgs[0], data=dict(pgs[0]["data"], has_more=False)), "3.8")
        fts = [wuwa._bili_at(i) for i in pgs[0]["data"]["items"]]
        gpin, _, apin = run_bf(lambda n, o: by_off[o], "3.7", D(2026, 11, 10, 12))
        p1_38 = json.loads(json.dumps(pgs[0], ensure_ascii=False).replace("3.7版本前瞻", "3.8版本前瞻"))
        p1_38["data"]["items"][0]["modules"]["module_author"]["pub_ts"] = p1_38["data"]["items"][8]["modules"]["module_author"]["pub_ts"]
        es_ok = True
        for dyn in (None, {"major": {"type": "MAJOR_TYPE_ARCHIVE", "archive": {"title": "《鸣潮》3.8版本前瞻特别通讯回顾"}}, "desc": {"text": "x"}},
                    {"major": {"type": "MAJOR_TYPE_LIVE_RCMD", "live_rcmd": {"content": json.dumps({"type": 1, "live_play_info": {"title": "《鸣潮》3.8版本前瞻特别通讯"}})}}},
                    {"desc": {"text": "#鸣潮# 3.8版本前瞻特别通讯现已定档"}}):
            p1 = json.loads(json.dumps(p1_38, ensure_ascii=False))
            if dyn is not None:
                p1["data"]["items"][0]["modules"]["module_dynamic"] = dyn
            g_es, _, a_es = run_bf(lambda n, o, p1=p1: p1 if o == "" else emp, "3.8")
            es_ok = es_ok and g_es is None and len(a_es["feed"]) == 1
        p1_f = json.loads(json.dumps(p1_38, ensure_ascii=False))
        p1_f["data"]["items"][0].update(type="DYNAMIC_TYPE_FORWARD", orig={"modules": {"module_dynamic": {"desc": {"text": "3.8版本前瞻抽奖"}}}})
        p1_f["data"]["items"][0]["modules"]["module_dynamic"] = {"desc": {"text": "恭喜中奖"}}
        p2_e = dict(pgs[1], data=dict(pgs[1]["data"], has_more=False))
        tr_pr, sd_pr = Trace.new(), tmpdir()
        with cap_logs(_b.log):
            _b._wuwa_poster_span("3.7", "余心所向九死未悔", "锁暝", D(2026, 10, 5, 12), lambda u: [], tr_pr,
                                 lambda p, d: {"data": {"list": []}}, lambda u, c: {"code": 0, "data": {"b_3": "B", "b_4": "B"}} if "finger/spi" in u else (nav if "/nav" in u else emp))
        _b.save_trace(sd_pr, D(2026, 10, 5, 12), "x", tr_pr)
        check("Bili WBI sign / paging / retry / early-stop / pinned / problem trace",
              (_b.bili_sign({"foo": "114", "bar": "514", "zab": 1919810}, "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45", 1702204169),
               _b.bili_sign({"host_mid": 1955897084, "offset": "", "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}', "features": "itemOpusStyle,listOnlyfans", "kw": "五一四", "odd": "(19)*!'x"},
                            "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45", 1759682552).endswith("w_rid=a3e791815ebb470da018ad03be1e556f"),
               _b.wuwa_bili_post(feed["data"]["items"], "3.7", now)[0], _b.wuwa_bili_post(feed["data"]["items"], "3.8", now),
               _b.bili_wbi_keys(nav), "isLogin" in str(error_of(lambda: _b.bili_wbi_keys({"code": -101, "data": {"isLogin": False}}), _b.BiliFeedProblem)),
               (gp3[0], gp3[2][2][0], len(ap3["opus"]) >= 1, [q["offset"] for q, _ in ap3["feed"]]),
               (grc[0], len({c for _, c in arc["feed"][:3]}), len({q["wts"] for q, _ in arc["feed"][:3]})),
               ("page 1" in eemp and "<0 items>" in eemp and len(aemp["feed"]) == _b._BILI_TRIES, '"code": -352' in e352, "shape changed" in eshp),
               ((gdp[0], len(adp["feed"])), (gold, len(aold["feed"])), (gend, len(aend["feed"]))),
               (fts[0] < D(2026, 11, 10, 12) - wuwa._BILI_OLDEST < sorted(fts)[1], gpin[0], len(apin["feed"])),
               (es_ok, len(run_bf(lambda n, o: p1_f if o == "" else p2_e, "3.8")[2]["feed"])),
               (len(tr_pr.problems), "opus feed page 1 listed nothing" in tr_pr.problems[0] and "space fallback failed" in tr_pr.problems[0],
                json.loads((sd_pr / "banners" / "2026-10-05.json").read_text(encoding="utf-8")).get("problems") == tr_pr.problems)),
              ("bar=514&foo=114&wts=1702204169&zab=1919810&w_rid=8f6f2b5b3d485fe1886cec6a0be8c5d4", True, "1253061864718336024", None,
               ("7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45"), True,
               (b_post, bili3, True, ["", pgs[0]["data"]["offset"], pgs[1]["data"]["offset"]]), (b_post, 3, 3), (True, True, True),
               ((b_post, 5), (None, 1), (None, 1)), (True, b_post, 3), (True, 2), (1, True, True)))

        # Gacha notice, 4 integrated _wuwa scenarios, gacha 502 fallback, first-half end + door trace
        ev3, gposts, n1005 = fxj("ww-kuro-events3-2026-10-05.json")["data"]["list"], fxj("ww-kuro-gacha-posts.json"), fxj("ww-notice-2026-10-05.json")
        det = lambda pid: gposts[pid]  # noqa: E731
        xin = Banner("鸣潮", "但愿长圆如此夜", ("心",), D(2026, 9, 30, 11), D(2026, 10, 22, 9, 59, 59))
        p37 = json.loads(json.dumps(gposts["1546583036413710336"], ensure_ascii=False).replace("身赴三途", "余心所向九死未悔").replace("2026年9月10日10:00", "2026年10月22日10:00").replace("2026年9月29日11:59", "2026年11月11日11:59"))
        p37["postTitle"] = "【3.7版本】[角色/武器活动唤取・第二期]"
        out37 = {"postId": "9990000000000000001", "postTitle": p37["postTitle"], "publishTime": 1792555200000, "eventType": 3}
        art38 = fxt("wuwa_site_article_5282.json").replace("2026年8月20日", "2026年11月12日").replace("3.6版本", "3.8版本")
        menu38 = json.dumps([{"articleId": 5500, "articleTitle": "《鸣潮》3.8版本更新维护预告", "articleType": 52, "startTime": "2026-10-21 12:00:00"}], ensure_ascii=False)
        def run_ww4(at, rimg, *, out=False, maint=False):
            evs = ev3 + ([out37] if out else [])
            kp = lambda p, d: {"data": {"list": evs if d.get("eventType") == 3 else events}} if "findEventList" in p else {"data": {"postDetail": p37 if str(d.get("postId")) == out37["postId"] else gposts.get(str(d.get("postId")), post37["data"]["postDetail"])}}  # noqa: E731
            tr, notes = Trace.new(), {}
            with patched(_b, _json=lambda u, *a, **k: n1005 if u == _b._WW_NOTICE else ({} if u.endswith("/wiki/core/homepage/getPage") else offline(u)),
                         _text=lambda u, *a, **k: (menu38 if maint else "[]") if u == _b._WW_SITE_ARTICLES else (art38 if u.endswith("/5500.json") else offline(u)),
                         parse_wuwa=lambda h, f: [xin]), cap_logs(_b.log):
                _, nxt = _b._wuwa(at, notes, tr, rimg, kp, lambda u, c: {})
            return nxt, tr, render([xin], at, {"鸣潮": nxt}, notes, tr)
        n1, t1, o1 = run_ww4(D(2026, 10, 5, 23), lambda u: None)
        n2, t2, o2 = run_ww4(D(2026, 10, 21, 13), lambda u: (_ for _ in ()).throw(AssertionError("no ocr")), out=True)
        n3, t3, o3 = run_ww4(D(2026, 10, 5, 23), lambda u: lines if u == img3 else [])
        n4, t4, o4 = run_ww4(D(2026, 10, 21, 13), lambda u: None, maint=True)
        k502 = lambda p, d: (_ for _ in ()).throw(OSError("库街区 502")) if d.get("eventType") == 3 else {"code": 200, "data": {"list": no_post}}  # noqa: E731
        with patched(_b, wuwa_calendar_image=lambda n: ("3.7", "1", "https://example.invalid/cal.png"), _wuwa_calendar_start=lambda *a, **k: None), cap_logs(_b.log) as cg:
            a_ok = _b._wuwa_second_half({}, "余心所向九死未悔", "锁暝", now, None, lambda u: lines if u == bili3 else [], None, Trace.new(), k502, bili_stub(feed))
            w_ok = [("唤取公告没取到" in m and "长图给出了" in m and not texts.plain(m.splitlines()[0])) for m in cg.warnings() if "唤取公告" in m]
            cg.clear()
            a_no = _b._wuwa_second_half({}, "余心所向九死未悔", "锁暝", now, None, lambda u: lines if u == bili3 else [], None, Trace.new(), k502, bili_stub(ended))
            w_no = any("唤取公告取不到" in m for m in cg.warnings())
        check("gacha notice + 4 _wuwa scenarios + gacha 502 fallback",
              (_b.wuwa_gacha_notice(ev3, det, "3.6", "身赴三途", D(2026, 9, 9, 13))[:3],
               _b.wuwa_gacha_notice(ev3, det, "3.6", "身赴三途", D(2026, 9, 9, 10, 30))[:3],
               _b.wuwa_gacha_notice(ev3, det, "3.7", "余心所向九死未悔", D(2026, 10, 5, 23))[:3],
               _b.wuwa_gacha_notice(ev3, det, None, "余心所向九死未悔", D(2026, 10, 5, 23)),
               (n1[0], "北京 10-22 10:00 开（第一期 09:59 结束后接着开，公告未出）" in o1 and not t1.withheld and any("9 期全中" in x for x in t1.sources)),
               (n2[0], "北京 10-22 10:00 开 · 11-11 11:59 结束" in o2 and any("9990000000000000001" in x for x in t2.sources)),
               ((n3[0], t3.until.get("鸣潮")), any("长图识别" in c and "推导 10-22 10:00 ✓" in c for c in t3.checks)),
               (any("3.8 维护 2026-11-12" in x for x in t4.sources), "北京 10-22 10:00 开（第一期 09:59 结束后接着开，公告未出）" in o4),
               (a_ok, w_ok, a_no, w_no)),
              (("公告原文", D(2026, 9, 10, 10), D(2026, 9, 29, 11, 59)), ("推导", D(2026, 9, 10, 10), None),
               ("推导", D(2026, 10, 22, 10), None), None, (D(2026, 10, 22, 10), True), (D(2026, 10, 22, 10), True),
               (span37, True), (True, True), (span37[0], [True], None, True)))

        # First-half end + door failures & trace
        tr_fh = Trace.new()
        kfh = lambda p, d: {"data": {"list": [] if d.get("eventType") == 3 else events}} if "findEventList" in p else post37  # noqa: E731
        def fhe(kg, kd, bd, ri, fe=None):
            tr = Trace.new()
            pf = {"parse_wuwa_poster_first_end": lambda ls: fe} if fe is not None else {}
            with patched(_b, _kuro_poster=lambda v, n, get=None: kd(), _bili_poster=lambda v, n, get=None: bd(), **pf), cap_logs(_b.log) as cap:
                g = _b._wuwa_first_half_end("3.8", D(2026, 10, 10, 12), ri, tr, kg, None)
            return g, cap.warnings(), {w: v for w, v in (x.split("｜")[2:] for x in tr.sources if "｜版本资讯门｜" in x)}
        dn, ek, ps = lambda *a, **k: (_ for _ in ()).throw(OSError("t")), lambda p, d: {"data": {"list": []}}, ("https://www.kurobbs.com/mc/post/1", "3.8版本资讯", [("https://img/1.png", 733, 10000)])  # noqa: E731
        g_all, w_all, _ = fhe(dn, dn, dn, lambda u: [])
        g_noo, w_noo, _ = fhe(dn, lambda: None, lambda: None, None)
        g_img, w_img, _ = fhe(ek, lambda: ps, lambda: None, lambda u: (_ for _ in ()).throw(OSError("img")))
        g_unp, w_unp, d_unp = fhe(ek, lambda: None, lambda: None, lambda u: [])
        g_res, w_res, d_res = fhe(dn, dn, lambda: ps, lambda u: [], D(2026, 12, 3, 9, 59))
        check("first-half notice/poster/doors/D210",
              (_b.wuwa_first_half_notice_end(ev3, det, "3.7", D(2026, 9, 30))[0], _b.wuwa_first_half_notice_end(ev3, det, "3.6", D(2026, 9, 9, 13))[0],
               _b.wuwa_first_half_notice_end(ev3, det, "3.8", D(2026, 10, 5, 23)), _b.wuwa_first_half_notice_end(ev3, det, "3.7", D(2026, 9, 1)),
               _b.parse_wuwa_poster_first_end(win37), _b.parse_wuwa_poster_first_end(win36),
               _b.parse_wuwa_poster_first_end([Line("先约电台", 400, 900, 200, 40), Line("活动时间", 112, 1673, 83, 24), Line("3．6版本更新后、2026年9月29日03：59（服务器时间）", 238, 1700, 630, 26)]),
               _b._next_line(D(2026, 11, 12, 11), "3.8版本第一期", False, "", D(2026, 11, 26, 9, 59), "版本更新维护 11-12 04:00～11:00 结束后开"),
               _b._wuwa_first_half_end("3.7", D(2026, 9, 29, 12), lambda u: win37 if u == img3 else [], tr_fh, kfh, offline),
               any("第一期 2026-10-22 09:59 结束" in x for x in tr_fh.sources),
               _b._wuwa_first_half_end("3.7", D(2026, 9, 29, 12), lambda u: [], Trace.new(), kfh, offline),
               (g_all, len(w_all) == 1 and all(x in w_all[0] for x in ("唤取公告", "库街区", "哔哩哔哩")) and not re.search(r"[A-Za-z]", w_all[0].split("\n")[0])),
               (g_noo, len(w_noo), g_img, len(w_img) == 1 and "第 1 张图" in w_img[0]),
               (g_unp, w_unp, d_unp),
               (g_res, len(w_res) == 1 and "唤取公告" in w_res[0], d_res["库街区"].startswith("取不到"), d_res["B 站"]),
               fhe(ek, lambda: ps, lambda: None, lambda u: None)[2]["库街区"].startswith("长图没读出来"),
               fhe(ek, lambda: ps, lambda: None, lambda u: [])[2]["库街区"]),
              (D(2026, 10, 22, 9, 59), D(2026, 9, 10, 9, 59), None, None, D(2026, 10, 22, 9, 59), D(2026, 9, 10, 9, 59), None,
               "· 下期：3.8版本第一期 · 北京 11-12 11:00 开（版本更新维护 11-12 04:00～11:00 结束后开） · 11-26 09:59 结束",
               D(2026, 10, 22, 9, 59), True, None, (None, True), (None, 1, None, True),
               (None, [], {"库街区": "没有这一帖", "B 站": "没有这一帖"}),
               (D(2026, 12, 3, 9, 59), True, True, "给出了 3.8 第一期的结束时刻 12-03 09:59"), True, "长图里没读到 3.8 第一期的结束时刻"))

    # WuWa history (42 spans, invariants, record_history, cache, isolation, missing-start recovery)
    hx = fxj("ww-history-2026-10-06.json")
    hist = _b.wuwa_history(hx["events"], lambda pid: hx["details"][pid], hx["articles"], lambda aid: json.dumps({"articleContent": hx["article_text"][str(aid)]}), D(2026, 10, 6, 12))
    by = {(h["ver"], h["part"], h["pools"][0] if h["pools"] else ""): h for h in hist}
    firsts = {h["ver"]: h for h in hist if h["part"] == "第一期" and (h["end"].hour, h["end"].minute) == (9, 59)}
    hd, sd_h, sd_m, fetched = tmpdir(), tmpdir(), tmpdir(), []
    bad_h = [dict(h, end=h["end"] + timedelta(hours=1)) if (h["ver"], h["part"]) == ("3.6", "第二期") else h for h in hist]
    ch = (_b.record_history(hd, "鸣潮", hist), _b.record_history(hd, "鸣潮", hist), _b.record_history(hd, "鸣潮", bad_h), _b.record_history(hd, "鸣潮", bad_h))
    hg, ag = ww_history_doors(hx, fetched)
    gh, chg_h = _b.update_wuwa_history(sd_h, D(2026, 10, 6, 12), hg, ag, budget=1000)
    nf1 = len(fetched)
    _b.update_wuwa_history(sd_h, D(2026, 10, 6, 12), hg, ag, budget=1000)
    nf_delta = len(fetched) - nf1
    with patched(_b, update_wuwa_history=lambda sd, n: ([], ["鸣潮往期「3.6 第二期」的起止变了"]), update_endfield_history=offline, update_arknights_history=lambda sd: ([], [])):
        uh = _b.update_history(sd_h, D(2026, 10, 6, 12))
    ag_no36 = lambda u: json.dumps([a for a in hx["articles"] if "3.6版本更新维护预告" not in str(a.get("articleTitle") or "")]) if u == _b._WW_SITE_ARTICLES else ag(u)  # noqa: E731
    gm, cm = _b.update_wuwa_history(sd_m, D(2026, 9, 15, 12), hg, ag_no36, budget=1000)
    sm = json.loads((sd_m / "banners" / "history.json").read_text(encoding="utf-8")).get("鸣潮") or {}
    gf, cf = _b.update_wuwa_history(sd_m, D(2026, 9, 15, 12), hg, ag, budget=1000)
    sf = json.loads((sd_m / "banners" / "history.json").read_text(encoding="utf-8")).get("鸣潮") or {}
    check("wuwa_history 42 spans + invariants + cache + missing-start recovery",
          (len(hist), any("ups" in h for h in hist),
           (by[("3.6", "第二期", "身赴三途")]["start"], by[("3.6", "第二期", "身赴三途")]["end"], by[("3.6", "第二期", "身赴三途")]["weapons"]),
           (by[("3.6", "第一期", "仙风玉影水天清")]["start"], by[("3.6", "第一期", "仙风玉影水天清")]["end"], by[("3.6", "第一期", "仙风玉影水天清")]["start_how"].startswith("3.6版本更新维护 08-20 04:00～11:00")),
           (by[("1.1", "第一期", "寒尽觉春生")]["start"], by[("2.3", "第二期", "诗与乐的交响")]["end"], ("3.5", "第一期", "忆旅回响") in by),
           [h["ver"] for h in hist if h["part"] == "第二期" and h["ver"] in firsts and h["ver"] != "3.4" and h["start"] != firsts[h["ver"]]["end"] + timedelta(minutes=1)],
           [h["ver"] for h in hist if not (h["start"] and h["start"] < h["end"])],
           sorted({h["ver"] for h in hist if h["part"] == "第二期"} - {h["ver"] for h in hist if h["part"] == "第一期"}),
           (ch[0], ch[1], len(ch[2]) == 1 and "3.6 第二期" in ch[2][0] and "09-29 11:59" in ch[2][0], ch[3]),
           (len(gh), chg_h, nf_delta, uh),
           (any(h["ver"] == "3.6" and h["start"] is None for h in gm), cm, "3.5|第二期" in sm, "3.6|第一期" in sm, all(h["start"] is not None for h in gf), cf, "3.6|第一期" in sf)),
          (42, False, (D(2026, 9, 10, 10), D(2026, 9, 29, 11, 59), ["千般渡"]), (D(2026, 8, 20, 11), D(2026, 9, 10, 9, 59), True),
           (D(2024, 6, 28, 13), D(2025, 6, 11, 11, 59), True), [], [], ["1.0"], ([], [], True, []),
           (42, [], 1, ["鸣潮往期「3.6 第二期」的起止变了"]), (True, [], True, False, True, [], True)))


# ------------------------------------------------------------ 5. Endfield

def _part_endfield_banners():
    """Endfield Skland/bulletin/CMS/briefing v1d6+v1d7, history replay, official fill & Skland backfill."""
    import ark_relay.features.banners as _b
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import endfield as _ef
    from ark_relay.features.banners import Banner, Trace, parse_endfield, parse_endfield_notice, render

    # Skland parse + silent guards + notice/pools/ends
    efp = fxj("endfield_pools.json")
    ef = parse_endfield(efp, lambda g: {"1683": "梨诺"}.get(g, ""))
    nup, ren, badp = (json.loads(json.dumps(efp)) for _ in range(3))
    nup[0]["chars"][0]["dotType"] = "label_type_normal"
    ren[0]["poolStartAt"] = ren[0].pop("poolStartAtTs")
    badp[0]["name"], badp[0]["poolEndAtTs"] = "坏池", "2026-09-02"
    with cap_logs(_b.log) as cp:
        gmix = parse_endfield(efp + badp, lambda g: "梨诺"); wbad = cp.warned("坏池")
        cp.clear(); gemp = parse_endfield([], lambda g: "梨诺"); wemp = cp.warned("")
    bhtml = ef_bulletin_html()
    pb = _b.endfield_pools_from_notice(bhtml)
    check("parse_endfield + silent guards + notice/pools/ends",
          ([b.name for b in ef], ef[0].chars, (ef[0].start.strftime("%m-%d %H:%M"), ef[0].end.strftime("%m-%d %H:%M")),
           parse_endfield(nup, lambda g: "梨诺"), raised(lambda: parse_endfield(ren, lambda g: "梨诺"), ValueError),
           [b.name for b in gmix], wbad, gemp, wemp,
           parse_endfield_notice(fxt("endfield_notice.html")),
           parse_endfield_notice("<p>■ 全新干员 6星干员【提弗洛斯】、5星干员【噗切娜】 ■ 全新武器 …</p><p>1.「冬猎」特许寻访 · 寻访说明：6星干员【提弗洛斯】获取概率提升</p>"),
           parse_endfield_notice(""), parse_endfield_notice("<p>只有更新维护时间</p>"),
           [(n, p, w.strftime("%m-%d %H:%M") if w else None, d) for n, p, w, d in pb],
           [(n, p) for n, p, w, d in pb if w and w > D(2026, 9, 12, 12) and d],
           {k: v.strftime("%m-%d %H:%M") for k, v in _b.endfield_pool_ends(bhtml).items()}),
          (["晨星于此闪耀"], ("梨诺",), ("08-09 12:00", "09-02 06:00"), [], "ValueError", ["晨星于此闪耀"], 1, [], 0,
           [("诀", "临渊望北"), ("梨诺", "晨星于此闪耀")], [("提弗洛斯", "冬猎")], [], [],
           [("提弗洛斯", "冬猎", None, True), ("伊冯", "绚丽异彩", "09-24 12:00", False)], [], {("提弗洛斯", "冬猎"): "09-30 11:59"}))

    # No token / name-502 / broken pool_ends / missing 版本更新说明 / honest crosschecks
    _, _, fl_nt, txt_nt, _ = collect_offline(_b, D(2026, 8, 20), [])
    two_p = json.loads(json.dumps(efp + efp))
    two_p[1]["name"], two_p[1]["chars"][0]["pcLink"] = "另一池", two_p[1]["chars"][0]["pcLink"].replace("=1683", "=1700")
    sk502 = lambda p: {"data": {"list": two_p}} if p == "/web/v1/wiki/char-pool" else (_ for _ in ()).throw(OSError("Skland 502"))  # noqa: E731
    o502, _, _ = ef_run(_b, D(2026, 8, 20), sk=sk502)
    _, _, fl502, txt502, c502 = collect_offline(_b, D(2026, 8, 20), [], sk_get=sk502)
    nhtml, sk_ln = fxt("endfield_notice.html"), sk_wiki(efp, "梨诺")
    obe, _, cbe = ef_run(_b, D(2026, 8, 20), sk=sk_ln, bulletin_html=nhtml, pool_ends=lambda h: (_ for _ in ()).throw(ValueError("bad")))
    _, _, cok = ef_run(_b, D(2026, 8, 20), sk=sk_ln, bulletin_html=nhtml)
    onv, _, cnv = ef_run(_b, D(2026, 8, 20), sk=sk_ln, bulletin_html="<p>预下载</p>", bulletin_title="预下载与\n更新预告")
    _, tc1, _ = ef_run(_b, D(2026, 8, 20), sk=sk_ln, bulletin_html=nhtml)
    jue_p = json.loads(json.dumps(efp)); jue_p[0].update(name="临渊望北", poolStartAtTs="1784700000", poolEndAtTs="1786247999")
    _, tc2, _ = ef_run(_b, D(2026, 8, 1), sk=sk_wiki(jue_p, "诀"), bulletin_html=nhtml)
    check("no-token / name-502 / broken pool_ends / missing 版本更新说明 / honest crosscheck",
          ([f for f in fl_nt if f.startswith("终末地")], block_of(txt_nt, "终末地"),
           type(o502).__name__, "1683、1700" in str(o502), [f for f in fl502 if f.startswith("终末地")],
           block_of(txt502, "终末地") == "终末地\n· 卡池：没取到（原因已推群）", c502.warned_exc("1683、1700"), c502.warned_exc("名字"),
           [b.chars for b in obe[0]], cbe.warned("版本更新说明"), any(r.exc_info for r in cbe.recs if r.levelno == logging.WARNING and "版本更新说明" in r.getMessage()),
           cok.warned("版本更新说明"), [b.chars for b in onv[0]], cnv.warned("公告取不到"), tc1.checks, tc2.checks),
          (["终末地（没有森空岛令牌）"], "终末地\n· 卡池：没取到（没有森空岛令牌；原因已推群）", "RuntimeError", True, ["终末地"], True, 1, 1,
           [("梨诺",)], 1, True, 0, [("梨诺",)], 1,
           ["终末地：森空岛=公告 ✓（公告没写结束时刻，只核了开始）"], ["终末地：森空岛=公告 ✓（公告开始写「版本更新后」，只核了结束）"]))

    # HTML news, CMS 11-banner history & replay, CMS code!=0, ef_next_from_rows
    nh, aef = fxt("ef_news_2026-09-12.txt"), {"6097": fxt("ef_news_6097.txt"), "1164": fxt("ef_news_1164.txt")}
    dcms = fx_root() / "ef-history-cms"
    cms_g = lambda u: (dcms / f"list-p{m.group(1)}.json").read_text(encoding="utf-8") if (m := re.search(r"[?&]page=(\d+)", u)) else (dcms / f"post-{re.search(r'/bulletin/(\w+)\?', u).group(1)}.json").read_text(encoding="utf-8")  # noqa: E731
    hrows, fmt, sd_ef = _b.endfield_history(cms_g), "%m-%d %H:%M", tmpdir()
    gr1, ch1 = _b.update_endfield_history(sd_ef, cms_g)
    ch2 = _b.update_endfield_history(sd_ef, cms_g)[1]
    hf = json.loads((sd_ef / "banners" / "history.json").read_text(encoding="utf-8"))
    hf["终末地"]["雪凇幽梦|提弗洛斯「冬猎」"] = [["2026-09-02 12:00", "2026-09-30 10:00"]]
    (sd_ef / "banners" / "history.json").write_text(json.dumps(hf, ensure_ascii=False), encoding="utf-8")
    ch3 = _b.update_endfield_history(sd_ef, cms_g)[1]
    cposts = _b.ef_cms_posts(cms_g)
    upto = lambda w: [p for p in cposts if p[2] <= ts_cn(w)]  # noqa: E731
    rep_bad = [r["who"] for r in _b.ef_banner_posts(cposts)
               for t in (D.fromtimestamp(r["posted"], tz=SERVER_TZ).replace(tzinfo=None) + timedelta(hours=1),)
               for mid in (r["start"] + (r["end"] - r["start"]) / 2,)
               if _b.ef_next_banner(upto(t), t) != ((None, r["who"]) if r["who"] == "弭弗「拳出无悔」" else (r["start"], r["who"]))
               or _b.ef_next_banner(upto(mid), mid) is not None]
    check("endfield HTML news + 11-banner history + ledger + full replay",
          (_b.endfield_next_from_news(D(2026, 9, 1, 20), get=lambda u: aef.get(u.rsplit("/", 1)[-1], nh) if u.rsplit("/", 1)[-1] != "news" else nh),
           _b.endfield_next_from_news(D(2026, 9, 12, 12), get=lambda u: aef.get(u.rsplit("/", 1)[-1], nh) if u.rsplit("/", 1)[-1] != "news" else nh),
           [(v, w, a.strftime(fmt), b.strftime(fmt)) for v, w, a, b, _ in hrows],
           all(s.startswith(_b._EF_NEWS + "/") for *_, s in hrows), [b for _, w, _, b, _ in hrows if w == "梨诺「晨星于此闪耀」"],
           _b.endfield_next_from_news(D(2026, 9, 1, 20), get=cms_g), _b.endfield_next_from_news(D(2026, 9, 3), get=cms_g),
           (len(gr1), ch1, ch2, len(ch3), "提弗洛斯" in ch3[0] and "09-30 10:00" in ch3[0]), rep_bad),
          ((D(2026, 9, 2, 12), "提弗洛斯「冬猎」"), None,
           [("公测", "莱万汀「熔火灼痕」", "01-22 11:00", "02-07 11:59"), ("公测", "洁尔佩塔「轻飘飘的信使」", "02-07 12:00", "02-24 11:59"),
            ("公测", "伊冯「热烈色彩」", "02-24 12:00", "03-12 06:00"), ("新潮起，故渊离", "汤汤「河流的女儿」", "03-12 12:00", "03-29 11:59"),
            ("新潮起，故渊离", "洛茜「狼珀」", "03-29 12:00", "04-17 06:00"), ("春晓时", "庄方宜「春雷动，万物生」", "04-17 12:00", "05-22 11:59"),
            ("寻遗散记", "弭弗「拳出无悔」", "06-05 12:00", "06-26 11:59"), ("寻遗散记", "卡缪「逐罪者」", "06-26 12:00", "07-16 06:00"),
            ("向渊行", "诀「临渊望北」", "07-16 12:00", "08-09 11:59"), ("向渊行", "梨诺「晨星于此闪耀」", "08-09 12:00", "09-02 06:00"),
            ("雪凇幽梦", "提弗洛斯「冬猎」", "09-02 12:00", "09-30 11:59")],
           True, [ef[0].end], (D(2026, 9, 2, 12), "提弗洛斯「冬猎」"), None, (11, [], [], 1, True), []))

    # Slice M: CMS code!=0, fallback, ef_next_from_rows 6 cases, briefing v1d6/v1d7, pre-listed/expired Skland pools
    fl_rl: list[str] = []
    _, tr_rl, _ = ef_run(_b, D(2026, 11, 7, 12), pages={_b._EF_CMS_LIST.format(page=1): json.dumps({"code": 10001, "msg": "rl", "data": None})}, failed=fl_rl)
    fb_g = lambda u: json.dumps({"code": 10001, "msg": "busy", "data": None}) if "api/bulletin?" in u else (
        '\\"cid\\":\\"7204\\",\\"tab\\":\\"news\\",\\"sticky\\":false,\\"title\\":\\"「烟火邀星河」特许寻访说明\\",\\"author\\":\\"\\",\\"displayTime\\":1793786400' if u == _b._EF_NEWS
        else ("概率提升的6星干员为【明河】 开放时间：2026/11/05 12:00 - 2026/11/26 06:00" if u == f"{_b._EF_NEWS}/7204" else offline(u)))  # noqa: E731
    nr_cases = [
        ([{"who": "祀「万物更新」", "start": D(2026, 10, 15, 12), "end": D(2026, 11, 5, 11, 59), "posted": ts_cn(D(2026, 11, 1, 10))},
          {"who": "明河「烟火邀星河」", "start": D(2026, 11, 5, 12), "end": None, "posted": ts_cn(D(2026, 10, 31, 12))}], D(2026, 11, 1, 12), (D(2026, 11, 5, 12), "明河「烟火邀星河」")),
        ([{"who": "明河「烟火邀星河」", "start": D(2026, 11, 5, 12), "end": None}, {"who": "祀「万物更新」", "start": D(2026, 10, 15, 12), "end": D(2026, 11, 5, 11, 59)}], D(2026, 10, 14, 12), (D(2026, 10, 15, 12), "祀「万物更新」")),
        ([{"who": "明河「烟火邀星河」", "start": D(2026, 11, 5, 12), "end": D(2026, 11, 26, 6), "posted": ts_cn(D(2026, 11, 25, 14))},
          {"who": "新人「新池」", "start": None, "end": D(2026, 12, 17, 11, 59), "posted": ts_cn(D(2026, 11, 25, 10))}], D(2026, 11, 25, 20), (None, "新人「新池」")),
        ([{"who": "明河「烟火邀星河」", "start": D(2026, 11, 5, 12), "end": None, "posted": ts_cn(D(2026, 11, 4, 12))}, {"who": "旧人「旧池」", "start": None, "end": None, "posted": ts_cn(D(2026, 1, 20, 12))}], D(2026, 11, 7, 12), None),
        ([{"who": "x「y」", "start": None, "end": D(2026, 1, 1)}], _EF_NOW, None),
        ([{"who": "x「y」", "start": None, "end": None}], _EF_NOW, (None, "x「y」")),
    ]
    check("CMS code!=0 + HTML fallback + ef_next_from_rows 6 cases",
          ("code=10001" in str(error_of(lambda: _b.ef_cms_posts(lambda u: json.dumps({"code": 10001, "data": None}), 1), ValueError)),
           "7204" in str(error_of(lambda: _b.ef_cms_posts(lambda u: json.dumps({"code": 0, "data": {"list": [{"cid": "7204", "title": "「烟火邀星河」特许寻访说明", "displayTime": 1793786400}], "total": 1}}, ensure_ascii=False) if "page=1" in u else json.dumps({"code": -1, "data": None}), 1), ValueError)),
           any("特许寻访说明" in p and "ValueError" in p for p in tr_rl.problems), fl_rl,
           _b.endfield_next_from_news(D(2026, 11, 1, 12), get=fb_g),
           [_b.ef_next_from_rows(rs, at) for rs, at, _ in nr_cases] == [w for *_, w in nr_cases]),
          (True, True, True, ["终末地（森空岛的当期卡池表是空的，官方公告也没读到）"], (D(2026, 11, 5, 12), "明河「烟火邀星河」"), True))

    pg6, bd6 = fxt("ef-briefing-v1d6/latest.html"), fxt("ef-briefing-v1d6/bundle.js")
    pg7, bd7 = fxt("ef-briefing-v1d7/latest.html"), fxt("ef-briefing-v1d7/bundle.js")
    js6, js7 = _b._EF_BRIEFING_JS.search(pg6).group(1), _b._EF_BRIEFING_JS.search(pg7).group(1)
    g6 = lambda u: pg6 if u == _b._EF_BRIEFING else (bd6 if u == js6 else offline(u))  # noqa: E731
    g7 = lambda u: pg7 if u == _b._EF_BRIEFING else (bd7 if u == js7 else offline(u))  # noqa: E731
    v6, r6 = _b.ef_briefing_banners(bd6); v7, r7 = _b.ef_briefing_banners(bd7)
    n6, n7 = {}, {}
    (got6, nxt6), t6, cok6 = ef_run(_b, D(2026, 10, 8, 12, 27), pages={_b._EF_BRIEFING: pg6, js6: bd6}, notes=n6)
    (got7, nxt7), t7, _ = ef_run(_b, D(2026, 11, 21, 21, 45), pages={_b._EF_BRIEFING: pg7, js7: bd7}, notes=n7)
    _, _, cbad6 = ef_run(_b, D(2026, 10, 8, 12, 27), pages={_b._EF_BRIEFING: pg6, js6: re.sub(r'openTime":"(\d{4})/(\d{1,2})/(\d{1,2}) ', r'openTime":"\1年\2月\3日 ', bd6)})
    sk2p = [{"name": "万物更新", "poolStartAtTs": str(ts_cn(D(2026, 10, 15, 12))), "poolEndAtTs": str(ts_cn(D(2026, 11, 5, 11, 59))), "chars": [{"dotType": "label_type_up", "pcLink": "x?gameEntryId=1001"}]},
            {"name": "烟火邀星河", "poolStartAtTs": str(ts_cn(D(2026, 11, 5, 12))), "poolEndAtTs": str(ts_cn(D(2026, 11, 26, 6))), "chars": [{"dotType": "label_type_up", "pcLink": "x?gameEntryId=1002"}]}]
    sk_both = lambda p: {"data": {"list": sk2p}} if p == "/web/v1/wiki/char-pool" else {"data": {"item": {"name": {"1001": "祀", "1002": "明河"}[p.split("id=")[-1]]}}}  # noqa: E731
    bt = "<p>■ 全新干员 6星干员【祀】【明河】 ■ 全新寻访及申领</p><p>1.「万物更新」特许寻访 开放时间：2026/10/15 12:00 - 2026/11/05 11:59 6星干员【祀】获取概率提升</p><p>2.「烟火邀星河」特许寻访 开放时间：2026/11/05 12:00 - 2026/11/26 06:00 6星干员【明河】获取概率提升</p>"
    bn = "<p>■ 全新干员 6星干员【祀】【明河】 ■ 全新寻访及申领</p><p>1.「万物更新」特许寻访 6星干员【祀】获取概率提升</p><p>2.「烟火邀星河」特许寻访 6星干员【明河】获取概率提升</p>"
    (gf1, nf1), tf1, _ = ef_run(_b, D(2026, 10, 25, 12), sk=sk_both, bulletin_html=bt)
    (_, nf2), _, _ = ef_run(_b, D(2026, 10, 25, 12), sk=sk_both, pages={_b._EF_BRIEFING: pg6, js6: bd6})
    (_, nexp), _, _ = ef_run(_b, D(2026, 11, 27, 12), sk=sk_wiki([sk2p[0]], "祀"), bulletin_html=bn)
    rf1 = render(gf1, D(2026, 10, 25, 12), {"终末地": nf1}, trace=tf1)
    check("briefing v1d6/v1d7 + _ef_brief_time + Skland future/expired filter",
          ([_b._ef_brief_time(s) for s in ("", "2026/10/15 7:00:00", "2026-11-05T11:59", "2026-12-23T11:59:00", "2026/11/25 7:00", "2026-11-25 07:00:00", "2026-11-25 07:00")],
           [raised(lambda s=s: _b._ef_brief_time(s), ValueError) for s in ("2026年10月15日 07:00", "2026-12-23T11:59:00Z")],
           (v6, [r["who"] for r in r6], r6[0]["open"], r6[0]["close"], r6[1]["open"], r6[1]["close"]),
           (_b.endfield_next_from_briefing(D(2026, 10, 8, 12, 27), set(), get=g6), _b.endfield_next_from_briefing(D(2026, 10, 16), {"祀"}, get=g6),
            _b.endfield_next_from_briefing(D(2026, 10, 8), {"祀", "明河"}, get=g6), _b.endfield_next_from_briefing(D(2026, 11, 6), set(), get=g6)),
           [r["who"] for r in _b.ef_briefing_banners(bd6.replace('"gachaPoolName":{"zh-cn":"万物更新"', '"gachaPoolName":{"zh-cn":""', 1))[1]],
           _b.ef_briefing_banners('var a=JSON.parse(\'{"characters":[{"id":"x"}]}\');'),
           [raised(lambda s=s: _b.ef_briefing_banners(s), ValueError) for s in ("!function(){}();", 'var a=JSON.parse(\'{"weapons":[]}\');')],
           "· 下期：万物更新 · 祀 · 「丹青渡」版本更新后开（版本 10-15 开启）" in render(got6, D(2026, 10, 8, 12, 27), {"终末地": nxt6}, notes=n6, trace=t6) and not t6.withheld,
           (v7, [r["who"] for r in r7], r7[0]["open"], r7[0]["listed"], r7[0]["close"], r7[0]["after_update"]),
           (_b.endfield_next_from_briefing(D(2026, 11, 21, 21, 45), {"明河"}, get=g7), _b.endfield_next_from_briefing(D(2026, 11, 21, 21, 45), {"小刻"}, get=g7), _b.endfield_next_from_briefing(D(2026, 11, 26, 12), set(), get=g7)),
           "· 下期：锻砧、行囊与蜜糖 · 小刻 · 「穿越甚大蘑境与你相逢」版本更新后开（版本 11-25 开启）" in render(got7, D(2026, 11, 21, 21, 45), {"终末地": nxt7}, notes=n7, trace=t7) and not t7.withheld,
           (cbad6.warned("新版本导览取不到"), nxt6, cok6.warned("新版本导览")),
           (nf1, "· 当期：万物更新 · 祀" in rf1 and "· 当期：烟火邀星河" not in rf1 and "· 下期：烟火邀星河 · 明河 · 北京 11-05 12:00 开 · 11-26 06:00 结束" in rf1, nf2, nexp)),
          ([None, D(2026, 10, 15, 7), D(2026, 11, 5, 11, 59), D(2026, 12, 23, 11, 59), D(2026, 11, 25, 7), D(2026, 11, 25, 7), D(2026, 11, 25, 7)],
           ["ValueError", "ValueError"], ("丹青渡", ["祀「万物更新」", "明河「烟火邀星河」"], None, D(2026, 11, 5, 11, 59), D(2026, 11, 5, 12), D(2026, 11, 26, 6)),
           ((None, "祀「万物更新」", "丹青渡", D(2026, 10, 15, 7)), (D(2026, 11, 5, 12), "明河「烟火邀星河」", "丹青渡", None), None, None),
           ["明河「烟火邀星河」"], ("", []), ["ValueError", "ValueError"], True,
           ("穿越甚大蘑境与你相逢", ["小刻「锻砧、行囊与蜜糖」"], None, D(2026, 11, 25, 7), D(2026, 12, 23, 11, 59), True),
           ((None, "小刻「锻砧、行囊与蜜糖」", "穿越甚大蘑境与你相逢", D(2026, 11, 25, 7)), None, None), True,
           (1, (None, "祀「万物更新」"), 0), ((D(2026, 11, 5, 12), "明河「烟火邀星河」"), True, (D(2026, 11, 5, 12), "明河「烟火邀星河」"), None)))

    # 11-08 official fill + 11-09 Skland backfill + _ef_end_check
    g8, nx8, tr8, c8 = ef_1107(_b)
    o8 = render(g8, _EF_NOW, {"终末地": nx8} if nx8 else {}, {}, tr8)
    gn1, nn1, tn1, _ = ef_1107(_b, D(2026, 11, 1, 12))
    on1 = render(gn1, D(2026, 11, 1, 12), {"终末地": nn1}, {}, tn1)
    gn27, _, tn27, _ = ef_1107(_b, D(2026, 11, 27, 12))
    fl_nb, fl_all = [], []
    gnb, _, tnb, cnb = ef_1107(_b, pages=ef_pages(_b, briefing=False), failed=fl_nb)
    _, _, tdis, _ = ef_1107(_b, pages=ef_pages(_b, bundle=bd6.replace('"openTime":"2026/11/5 12:00:00"', '"openTime":"2026/11/5 13:00:00"')))
    _, _, _, call_d = ef_1107(_b, pages={}, bulletin=False, failed=fl_all)
    gsk, _, tsk, csk = ef_1107(_b, sk=sk_wiki([{"name": "烟火邀星河", "poolStartAtTs": "1794024000", "poolEndAtTs": "1795644000", "chars": [{"dotType": "label_type_up", "pcLink": "x?gameEntryId=2001"}]}], "明河"))
    gnl, tnl = [], Trace.new()
    _ef._ef_fill(gnl, [], [{"op": "明河", "pool": "", "debut": True, "starts": {}, "ends": {}, "by": ["特许寻访说明"], "start": D(2026, 11, 5, 12), "end": None}], _EF_NOW, tnl)
    def run_1109(ets=None):
        pl = fxj("ef-1109/char_pool.json")
        if ets is not None:
            pl["list"][0]["poolEndAtTs"] = ets
        return ef_1107(_b, D(2026, 11, 9, 21, 46), sk=lambda p: {"data": pl} if p == "/web/v1/wiki/char-pool" else {"data": {"item": {"name": "明河"}}})
    g9, nx9, t9, _ = run_1109(); g9m, _, t9m, _ = run_1109("1795644000")
    ske = Banner("终末地", "烟火邀星河", ("明河",), D(2026, 11, 5, 12), D(2026, 11, 25, 6))
    rowe = {"op": "明河", "pool": "烟火邀星河", "end": D(2026, 11, 26, 6), "ends": {"新版本导览": D(2026, 11, 26, 6), "特许寻访说明": D(2026, 11, 27, 6)}}
    ted1, ted2 = Trace.new(), Trace.new()
    ske2 = replace(ske, end=D(2026, 11, 27, 6))
    check("11-08 official fill + 11-09 Skland backfill + _ef_end_check",
          ([(b.name, b.chars, b.start, b.end) for b in g8], "· 当期：烟火邀星河 · 明河 · 北京 11-26 06:00 结束 · 剩 18 天 6 小时" in o8 and "当期无新角色卡池" not in block_of(o8, "终末地"),
           len(c8.warned_msgs("烟火邀星河")) == 1 and not re.search(r"[A-Za-z]", c8.warned_msgs("烟火邀星河")[0].split("\n")[0]),
           tr8.opens, nx8, "11-26 06:00" in tr8.ends,
           (nn1, tn1.until.get("终末地"), "· 下期：烟火邀星河 · 明河 · 北京 11-05 12:00 开 · 11-26 06:00 结束" in on1 and "· 当期：万物更新 · 祀 · 北京 11-05 11:59 换池" in on1 and not tn1.withheld),
           (_ef._ef_until(None, [], Trace.new()), _ef._ef_until((None, "x「y」"), [], Trace.new()), gn27, tn27.opens),
           ([(b.name, b.end) for b in gnb], "· 当期：烟火邀星河 · 明河 · 版本更新维护前结束（几点官方还没公布）" in render(gnb, _EF_NOW, {}, {}, tnb, fl_nb),
            any("✗" in c and "烟火邀星河" in c for c in tnb.checks), cnb.warned("新版本导览取不到"), fl_nb),
           any("各官方来源的开始时刻对不上 ✗" in c for c in tdis.checks), (fl_all, call_d.warned("三个官方来源也都没读到")),
           ([b.chars for b in gsk], [c for c in tsk.checks if "补进当期 ✓" in c], csk.warned("补进当期"), gnl, tnl.opens),
           ([(b.start, b.end) for b in g9], [c for c in t9.checks if "✗" in c], len([c for c in t9.checks if "已按" in c and "补正 ✓" in c]),
            "· 当期：烟火邀星河 · 明河 · 北京 11-26 06:00 结束 · 剩 16 天 8 小时" in render(g9, D(2026, 11, 9, 21, 46), {"终末地": nx9} if nx9 else {}, {}, t9),
            [b.end for b in g9m], "终末地：森空岛和新版本导览的结束时刻对得上 ✓（11-26 06:00）" in t9m.checks,
            (_ef._ef_end_check(ske, [rowe], D(2026, 11, 9, 21, 46), ted1) is ske, ted1.checks),
            (_ef._ef_end_check(ske2, [{**rowe, "ends": {"新版本导览": rowe["end"]}}], D(2026, 11, 26, 8), ted2) is ske2, any("✗" in c and "官方已经结束" in c for c in ted2.checks)))),
          ([("烟火邀星河", ("明河",), D(2026, 11, 5, 12), D(2026, 11, 26, 6))], True, True,
           [["终末地", "烟火邀星河", "明河", "2026-11-05 12:00", "2026-11-26 06:00", "版本更新说明、特许寻访说明、新版本导览"]], None, True,
           ((D(2026, 11, 5, 12), "明河「烟火邀星河」"), D(2026, 11, 26, 6), True), (None, None, [], []),
           ([("烟火邀星河", None)], True, True, 1, []), True, (["终末地（森空岛的当期卡池表是空的，官方公告也没读到）"], 1),
           ([("明河",)], [], 0, [], []),
           ([(D(2026, 11, 5, 12), D(2026, 11, 26, 6))], [], 2, True, [D(2026, 11, 26, 6)], True, (True, []), (True, True))))


# ------------------------------------------------------------ 6. Domestic Yituliu / JS AST / 302 guard / event expiry

def _part_yituliu_domestic_and_event_expiry():
    """Domestic Yituliu chunk extraction, JS/AST parser, same-origin & 302 overseas guard, event expiry."""
    import ark_relay.features.banners as _b
    from ark_relay.core import plan as _plan
    from ark_relay.features.banners import Trace, parse_ak_schedule, render

    # Fixture Yituliu prediction guard vs announced
    ak_js_fx, ef_rows_fx, page_ak = fxt("ak_schedule.js"), fxj("ef_pool_info_table_2026-10-01.json"), fxt("prts_limited_page.html")
    def run_ak_yt(js):
        tr = Trace.new()
        with patched(_b, _json=offline, _text=lambda u, *a, **k: page_ak if u.startswith(_b._PRTS_PAGE) else (js if u in _b._AK_SCHEDULE else offline(u))), cap_logs(_b.log):
            return _b._arknights(D(2026, 9, 20, 12), trace=tr)[1], tr
    np, trp = run_ak_yt(ak_js_fx)
    na, tra = run_ak_yt(re.sub(r'(id: "thanksgiving"[^}]*?)accuracyFlag:\s*false', r"\1", ak_js_fx))
    ef_fut = [dict(ef_rows_fx[-1], poolName="某池", character="某人", poolStart="2026/10/14 12:00:00", poolEnd="2026/11/04 12:00:00")]
    tre = Trace.new()
    with patched(_b, _json=offline, _text=lambda u, *a, **k: json.dumps(ef_rows_fx + ef_fut, ensure_ascii=False) if u in _b._EF_YITULIU else offline(u)), cap_logs(_b.log):
        gey, ney = _b._endfield(None, lambda p: {"data": {"list": []}}, D(2026, 10, 1, 0, 20), trace=tre)
    check("Yituliu prediction suppressed vs announced",
          ([(n, f"{d:%Y-%m-%d}", ok) for n, d, ok in parse_ak_schedule(ak_js_fx)], parse_ak_schedule(""), _b.parse_ef_yituliu(ef_rows_fx)[-1],
           np, any("感谢庆典 2026-11-01（一图流预测，不写）" in x for x in trp.sources), "感谢庆典" in render([], D(2026, 9, 20, 12), {}, trace=trp),
           na, "· 下期：感谢庆典 · 北京 11-01 开" in render([], D(2026, 9, 20), {"明日方舟": na}, trace=tra),
           (gey, ney), any("终末地｜一图流" in x and "某人「某池」 2026-10-14（一图流预测，不写）" in x for x in tre.sources)),
          ([("P3R联动", "2026-09-04", False), ("感谢庆典", "2026-11-01", False)], [], ("提弗洛斯", "提弗洛斯", D(2026, 9, 2, 12), D(2026, 9, 30, 12)),
           None, True, False, (D(2026, 11, 1), "「感谢庆典」"), True, ([], None), True))

    # Domestic chunk discovery + same-origin allowlist + tricky JS/AST + DoS linearity + UTF-16 surrogates
    ak_html = '<link rel="modulepreload" href="/assets/vendor-999.js"><script type="module" src="/assets/main-AbCd1234.js"></script>'
    ak_js = 'const g=[{id:"old",name:"已关闭池",startDate:"2027-01-01",disabled:!0,accuracyFlag:!0},{id:"cn_new",name:"新年限定",startDate:"2027-02-01",disabled:!1,accuracyFlag:!1},{"id":"ann","name":"官宣活动池","startDate":"2027-03-15","disabled":false,"accuracyFlag":!0}];'
    ef_map = {_b._EF_YITULIU_PAGE: '<script type="module" src="/_nuxt/EntryHash.js"></script>',
              "https://ef.yituliu.cn/_nuxt/EntryHash.js": 'const r=[{path:"/tools/gacha-calculator",component:()=>be(()=>import("./CalcRoute.js"),[])}];',
              "https://ef.yituliu.cn/_nuxt/CalcRoute.js": 'import{p as tbl}from"./PoolTableData.js";console.log(tbl);',
              "https://ef.yituliu.cn/_nuxt/PoolTableData.js": 'const e=[{poolName:"小刻",character:"小刻",poolStart:"2026/11/25 12:00:00",poolEnd:"2026/12/23 12:00:00"},{"poolName":"未来池","character":"新干员","poolStart":"2026-12-23 12:00:00","poolEnd":"2027-01-14 06:00:00"}];'}
    t0 = time.monotonic()
    parse_ak_schedule("(/[" * 8000)
    surr = [r[0] for r in parse_ak_schedule(r'x=[{name:"\ud83d\ude00甲",startDate:"2027-03-04"},{name:"\ud842\udfb7乙",startDate:"2027-03-05"},{name:"\ud83d丙\ude00",startDate:"2027-03-06"}]')]
    check("domestic chunks + allowlist + JS/AST edge cases + DoS + UTF-16",
          (_b.extract_ak_schedule_urls(ak_html), _b._fetch_ak_schedule(get=lambda u: ak_html if u == _b._AK_YITULIU_HOME else ak_js),
           _b._fetch_ef_yituliu(get=lambda u: ef_map[u]),
           _b.extract_ak_schedule_urls('<script src="https://cdn.jsdelivr.net/npm/x@1/assets/main-bad.js"></script><script src="//cdn.jsdelivr.net/npm/x@1/assets/main-bad2.js"></script><script src="https://ark.yituliu.cn.evil.com/assets/main-spoof.js"></script><script src="https://unpkg.com/pkg/assets/main-ext.js"></script><script src="https://cdn.yituliu.cn/assets/vendor-sub.js"></script><script src="/assets/index-ok.js"></script>'),
           _b.extract_ef_nuxt_chunks('<script src="https://cdn.jsdelivr.net/_nuxt/bad.js"></script><script src="https://evil.example/_nuxt/bad2.js"></script><script src="/_nuxt/EntryOk.js"></script>'),
           _b.extract_ef_gacha_chunks('const r=[{path:"/tools/gacha-calculator",component:()=>import("https://cdn.jsdelivr.net/evil.js")},{path:"/tools/gacha-calculator",component:()=>import("./SafeCalc.js")}];', "https://ef.yituliu.cn/_nuxt/EntryOk.js"),
           parse_ak_schedule('(function(){const s=x.replace(/"/g,"\'");return {data:[{nickname:"别名","nickname":"双引号别名",sub_name:"子名",is_disabled:!0,tags:{name:"内部假名",disabled:!0,deep:{k:"v"}},name:"限定·丁{特别}",startDate:"2027-01-05",accuracyFlag:!0},{name:"常驻·戊",startDate:"2027-02-01",tags:{limited:!1},accuracyFlag:!1}]};})();'),
           _b.parse_ef_yituliu('const m=()=>{return [{sub_character:"假",meta:{character:"内假",poolName:"内池"},character:"真干员",poolName:"真卡池",poolStart:"2027-01-01 12:00:00",poolEnd:"2027-01-20 11:59:59"}]};'),
           [r[0] for r in parse_ak_schedule('o=[{name:"前半甲",startDate:"2027-01-05"}];const u=e=>/^https?:\\/\\//.test(e),q=x=>/["\']/.test(x);p=[{name:"后半乙",startDate:"2027-01-06"}];')],
           [(r[0], r[1]) for r in _b.parse_ef_yituliu('const u=e=>/^https?:\\/\\//.test(e);const e=[{character:"真甲",poolName:"池甲",poolStart:"2027-01-01 12:00:00",poolEnd:"2027-01-20 11:59:59",sub:{character:"内假",poolName:"内池",poolStart:"2027-09-01 12:00:00",poolEnd:"2027-09-20 11:59:59"}}];')],
           [r[0] for r in parse_ak_schedule('[{name:"真丁",desc:`${x?`}`:""}`,startDate:"2027-01-08"}]')],
           [r[0] for r in parse_ak_schedule('[{desc:"name:\'假\'",name:"真",startDate:"2027-01-18"}]')],
           [r[0] for r in parse_ak_schedule('[{name:"真子",startDate:"2027-01-17",sub:{name:"内子",startDate:"2027-09-09"}}]')],
           [r[0] for r in parse_ak_schedule('p=[{name:"乙",startDate:"2027-01-02"}];if(a)/\'/.test(b);o=[{name:"甲",startDate:"2027-01-03",tags:{l:!0}}];')],
           [r[0] for r in parse_ak_schedule('{name:"4.0版本",startDate:"2027-01-01",pools:[{name:"甲",startDate:"2027-01-02"},{name:"乙",startDate:"2027-01-03"}]}')],
           time.monotonic() - t0 < 0.2, surr, all(isinstance(s.encode("utf-8"), bytes) for s in surr)),
          (["https://ark.yituliu.cn/assets/main-AbCd1234.js", "https://ark.yituliu.cn/assets/vendor-999.js"],
           ("https://ark.yituliu.cn/assets/main-AbCd1234.js", [("新年限定", D(2027, 2, 1), False), ("官宣活动池", D(2027, 3, 15), True)]),
           ("https://ef.yituliu.cn/_nuxt/PoolTableData.js", [("小刻", "小刻", D(2026, 11, 25, 12), D(2026, 12, 23, 12)), ("新干员", "未来池", D(2026, 12, 23, 12), D(2027, 1, 14, 6))]),
           ["https://ark.yituliu.cn/assets/index-ok.js", "https://cdn.yituliu.cn/assets/vendor-sub.js"],
           ["https://ef.yituliu.cn/_nuxt/EntryOk.js"], ["https://ef.yituliu.cn/_nuxt/SafeCalc.js"],
           [("限定·丁{特别}", D(2027, 1, 5), True), ("常驻·戊", D(2027, 2, 1), False)],
           [("真干员", "真卡池", D(2027, 1, 1, 12), D(2027, 1, 20, 11, 59, 59))], ["前半甲", "后半乙"], [("真甲", "池甲")],
           ["真丁"], ["真"], ["真子"], ["乙", "甲"], ["甲", "乙"], True, ["😀甲", "𠮷乙", "\ufffd丙\ufffd"], True))

    # 302 redirect to jsDelivr blocked with 0 proxy CONNECT
    seen_conn: list[str] = []
    class _R302(BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(302); self.send_header("Location", "https://cdn.jsdelivr.net/npm/fake/assets/main.js"); self.end_headers()
        def log_message(self, *a): pass
    class _P302(BaseHTTPRequestHandler):
        def do_CONNECT(self): seen_conn.append(self.path); self.send_response(403); self.end_headers()
        def log_message(self, *a): pass
    sa, sp = HTTPServer(("127.0.0.1", 0), _R302), HTTPServer(("127.0.0.1", 0), _P302)
    for srv in (sa, sp):
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    ekeys = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
    sv_env = {k: os.environ.get(k) for k in ekeys}
    try:
        os.environ["HTTPS_PROXY"] = os.environ["https_proxy"] = f"http://127.0.0.1:{sp.server_port}"
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
        urllib.request.install_opener(urllib.request.build_opener())
        blk = error_of(lambda: _b._text(f"http://127.0.0.1:{sa.server_port}/assets/main.js", _b._UA_BROWSER, timeout=5), _b.ForbiddenOverseasError) is not None
        check("302 to jsDelivr blocked + 0 CONNECT", (blk, seen_conn), (True, []))
    finally:
        for srv in (sa, sp): srv.shutdown(); srv.server_close()
        for k, v in sv_env.items(): os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    # MAA activity_countdown event expiry & error dedup
    etmp = tmpdir(); os.environ.update(ARK_STATE_DIR=str(etmp), ARK_HISTORY_DIR=str(etmp))
    enow = D(2026, 8, 24, 22, 27, tzinfo=timezone(timedelta(hours=8)))
    def ecache(nm, end):
        p = etmp / f"{nm}.json"
        p.write_text(json.dumps({"Official": {"sideStoryStage": {"a": {"Activity": {"StageName": nm, "TimeZone": 8, "UtcExpireTime": end.strftime("%Y/%m/%d %H:%M:%S")}}}}}), encoding="utf-8")
        return p
    o277 = _plan.activity_countdown(None, now=enow, cache_path=ecache("酸橙", enow - timedelta(days=2, hours=18, minutes=28)))
    oold = _plan.activity_countdown(None, now=enow, cache_path=ecache("红丝绒", enow - timedelta(days=3, minutes=1)))
    o5m = _plan.activity_countdown(None, now=enow, cache_path=ecache("刚结束", enow - timedelta(minutes=5)))
    olive = _plan.activity_countdown(None, now=enow, cache_path=ecache("墟", enow + timedelta(days=7, hours=5)))
    _plan._last_error.pop("activity", None)
    brk = etmp / "broken.json"; brk.write_text("{not json", encoding="utf-8")
    with cap_logs(_plan.log) as ce:
        r1 = _plan.activity_countdown(None, now=enow, cache_path=brk); n1 = len(ce.recs)
        _plan.activity_countdown(None, now=enow, cache_path=brk); n2 = len(ce.recs)
        _plan.activity_countdown(None, now=enow, cache_path=ecache("又好了", enow + timedelta(days=1)))
        rm = _plan.activity_countdown(None, now=enow, cache_path=etmp / "none.json")
        check("activity_countdown windows + error dedup + recovery + missing INFO",
              ("已于" in o277 and "活动商店" in o277 and "换关" not in o277 and "此提醒还会出现" in o277 and "还会出现 5 时" in o277,
               oold.strip(), "还会出现 2 天 23 时" in o5m, "已于" not in olive and "剩" in olive and "结束" in olive,
               r1, ce.warned("活动表读不了"), n2 == n1, "activity" in _plan._last_error, rm, [r.levelno for r in ce.recs if "活动表还没有" in r.getMessage()]),
              (True, "", True, True, "", 1, True, False, "", [logging.INFO]))


# ------------------------------------------------------------ 7. Skland client

def _part_skland_client():
    """Skland auth/did/refresh, signing+skew, HTTP error/retry, sync guard, roles, annihilation."""
    from ark_relay.core import skland

    sk_err = lambda fn: str(error_of(fn, skland.SklandError) or "")  # noqa: E731
    class GzResp:
        def __init__(self, body: dict, gz: bool):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self._raw, self.headers = (gzip.compress(raw), {"Content-Encoding": "gzip"}) if gz else (raw, {})
        def read(self): return self._raw
        def __enter__(self): return self
        def __exit__(self, *a): return False

    sent, ans = [], {}
    def fake_open(req, timeout=None):
        u = req.full_url
        sent.append({"url": u, "body": json.loads(req.data.decode()) if req.data else None, "headers": {k.lower(): v for k, v in req.header_items()}})
        a = ans[u.split("?")[0]]
        return GzResp(a(u) if callable(a) else a, gz=len(sent) % 2 == 0)

    cred = skland.Cred(cred="c", token="t", userId="u", dId="Bdev")
    bind = lambda *roles: {"code": 0, "data": {"list": [{"appCode": "arknights", "bindingList": [{"uid": "1923", "channelMasterId": "1"}]},
                                                        {"appCode": "endfield", "bindingList": [{"uid": "2474", "channelMasterId": "1", "roles": [{"roleId": r, "serverId": s} for r, s in roles]}]}]}}  # noqa: E731
    with patched(skland.urllib.request, urlopen=fake_open):
        skland._did_cache = ""
        ans[skland.V4_URL] = {"code": 1101, "msg": "参数错误"}; ed1 = sk_err(skland.get_did)
        ans[skland.V4_URL] = {"code": 1100, "detail": {}}; ed2 = sk_err(skland.get_did)
        ans[skland.V4_URL] = {"code": 1100, "detail": {"deviceId": "XYZ"}}
        d1, nd = skland.get_did(), len(sent); d2, nd2 = skland.get_did(), len(sent); skland._did_cache = ""
        ans[skland.GRANT_URL] = {"status": 1, "msg": "token 过期"}; el1 = sk_err(lambda: skland.login("tok", "Bdev"))
        ans[skland.GRANT_URL], ans[skland.CRED_URL] = {"status": 0, "data": {"code": "CODE"}}, {"code": 10002, "message": "设备信息无效"}
        el2 = sk_err(lambda: skland.login("tok", "Bdev"))
        ans[skland.CRED_URL] = {"code": 0, "data": {"cred": "CR", "token": "TK", "userId": 42}}
        cok = skland.login("tok", "Bdev"); reql = sent[-1]
        ans[skland.REFRESH_URL] = {"code": 10001, "message": "操作失败"}; erf = sk_err(lambda: skland.refresh(cred))
        skland._synced, skland._clock_skew = False, 0
        ans[skland.REFRESH_URL] = {"code": 0, "timestamp": str(int(skland.time.time()) + 30), "data": {"token": "NEW"}}
        rok, skew = skland.refresh(cred), (abs(skland._clock_skew - 30) <= 1, skland._synced)
        ans[skland.BINDING_URL] = {"code": 10000, "message": "未登录"}; ebd = sk_err(lambda: skland.bindings(cred))
        ans[skland.BINDING_URL] = bind(("111", "1"))
        bok, hbd, r1 = [a["appCode"] for a in skland.bindings(cred)], sent[-1]["headers"], skland.endfield_role(cred)
        ans[skland.BINDING_URL] = bind(("111", "1"), ("111", "1")); rdup = skland.endfield_role(cred)
        ans[skland.BINDING_URL] = bind(("111", "1"), ("222", "2"))
        mexc, rnam, ems = error_of(lambda: skland.endfield_role(cred), skland.SklandError), skland.endfield_role(cred, role_id="222"), sk_err(lambda: skland.endfield_role(cred, role_id="333"))
        ans[skland.BINDING_URL] = {"code": 0, "data": {"list": [{"appCode": "arknights", "bindingList": []}]}}; eno = sk_err(lambda: skland.endfield_role(cred))
        ans[skland.BINDING_URL] = bind(("111", "1")); skland._synced = False
        rf0 = sum(1 for s in sent if s["url"] == skland.REFRESH_URL)
        ans[skland.ENDFIELD_CARD_URL] = lambda u: {"code": 0, "data": {"detail": {"url": u}}}
        c1, rf1 = skland.endfield_card(cred), sum(1 for s in sent if s["url"] == skland.REFRESH_URL)
        ans[skland.BINDING_URL] = bind(("111", "1"), ("222", "2"))
        ec2, c2, c3 = sk_err(lambda: skland.endfield_card(cred)), skland.endfield_card(cred, "222"), skland.endfield_card(cred, "222", "2")
        ans[skland.ENDFIELD_CARD_URL] = {"code": 10003, "message": "时间戳过期"}; ece = sk_err(lambda: skland.endfield_card(cred, "111", "1"))
    check("Skland auth / bindings / roles / card",
          ("参数错误" in ed1 and "deviceId" in ed2, (d1, d2, nd2 == nd), "token 过期" in el1 and "设备信息无效" in el2,
           (cok.cred, cok.token, cok.userId, cok.dId, reql["body"], reql["headers"].get("did"), "TK" in repr(cok) or "CR" in repr(cok)),
           ("刷新失败" in erf, rok.token, skew), ("未登录" in ebd, bok, bool(hbd.get("sign")) and hbd.get("cred") == "c"),
           (r1, rdup, type(mexc).__name__, getattr(mexc, "roles", None), "2 个终末地角色" in str(mexc), rnam, "333" in ems, "没找到" in eno),
           (rf1 == rf0 + 1, "roleId=111&serverId=1" in c1["detail"]["url"], "2 个终末地角色" in ec2,
            "roleId=222&serverId=2" in c2["detail"]["url"], "roleId=222&serverId=2" in c3["detail"]["url"], "时间戳过期" in ece)),
          (True, ("BXYZ", "BXYZ", True), True, ("CR", "TK", "42", "Bdev", {"code": "CODE", "kind": 1}, "Bdev", False),
           (True, "NEW", (True, True)), (True, ["arknights", "endfield"], True),
           (("111", "1"), ("111", "1"), "SklandMultiRole", [("111", "1"), ("222", "2")], True, ("222", "2"), True, True),
           (True, True, True, True, True, True)))

    # HTTP 403/503 + signing + sync guard + arknights_uid/annihilation
    uc, hits = "https://zonai.skland.com/web/v1/game/endfield/card/detail?roleId=1&serverId=1", []
    ref = lambda code, b: (lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, code, "E", email.message.Message(), io.BytesIO(b))))  # noqa: E731
    with patched(skland, _sleep=lambda s: None):
        with patched(skland.urllib.request, urlopen=ref(403, '{"code":10001,"message":"操作失败，请稍后重试"}'.encode())):
            s403 = str(error_of(lambda: skland._get(uc, {}), Exception) or "")
        with patched(skland.urllib.request, urlopen=ref(403, b"<html>nope</html>")):
            rhtml = raised(lambda: skland._get(uc, {}), Exception)
        with patched(skland.urllib.request, urlopen=lambda req, timeout=None: ref(503, b"busy")(req) if (hits.append(1) or len(hits) == 1) else Body(b'{"code":0,"data":{"ok":1}}')):
            ok503, n503 = skland._get(uc, {}), len(hits)
        hits.clear()
        with patched(skland.urllib.request, urlopen=lambda req, timeout=None: (hits.append(1), ref(403, '{"code":10001,"message":"nope"}'.encode())(req))[1]):
            error_of(lambda: skland._get(uc, {}), skland.SklandError); n403 = len(hits)

    fts, scred, us = 1757000000, skland.Cred(cred="CRED-abc", token="TOKEN-xyz", userId="u1", dId="DID-1"), "https://zonai.skland.com/api/v1/game/player/binding?uid=1"
    exp = lambda ts, did: hashlib.md5(hmac.new(b"TOKEN-xyz", f"/api/v1/game/player/bindinguid=1{ts}" f'{json.dumps({"platform": "3", "timestamp": str(ts), "dId": did, "vName": "1.0.0"}, separators=(",", ":"))}'.encode(), hashlib.sha256).hexdigest().encode()).hexdigest()  # noqa: E731
    dc: list[int] = []
    with patched(skland, time=type("t", (), {"time": staticmethod(lambda: float(fts))})(), get_did=lambda: (dc.append(1), "DID-NEW")[1]):
        skland._clock_skew = 0; sn0, h0 = skland.server_now(), skland.sign_headers(scred, us)
        skland._clock_skew = 37; sn37 = skland.server_now()
        skland._clock_skew = -12; snm = skland.server_now()
        skland._clock_skew = 60; h60 = skland.sign_headers(scred, us)
        skland._clock_skew = 0
        hb = skland.sign_headers(skland.Cred(cred="CRED-abc", token="TOKEN-xyz"), us)
        ho = skland.sign_headers(skland.Cred(cred="CRED-abc", token="TOKEN-OTHER", dId="DID-1"), us)

    scalls: list[str] = []
    sg_res = []
    with patched(skland, _get=lambda u, h: (scalls.append(u.split("?")[0]), {"code": 0, "timestamp": 2_000_000_000, "data": {"token": "N"}} if u.startswith(skland.REFRESH_URL) else {"code": 0, "data": {"list": []}})[1]):
        for fn, tgt in ((lambda: skland.get(scred, "/api/v1/game/x"), skland.ZONAI + "/api/v1/game/x"), (lambda: skland.bindings(scred), skland.BINDING_URL)):
            skland._synced, skland._clock_skew = False, 0; scalls.clear(); fn(); c_1 = list(scalls); scalls.clear(); fn(); sg_res.append((c_1 == [skland.REFRESH_URL, tgt], scalls == [tgt]))

    apps = lambda *roles: [{"appCode": "endfield", "bindingList": [{"uid": "e1", "roles": []}]}, {"appCode": "arknights", "bindingList": list(roles)}]  # noqa: E731
    def uid_of(lst):
        with patched(skland, bindings=lambda c: lst):
            return skland.arknights_uid(None) if error_of(lambda: skland.arknights_uid(None), skland.SklandError) is None else "SklandError"
    aa: list[str] = []
    def ann_of(a):
        with patched(skland, bindings=lambda c: apps({"uid": "22", "isDefault": True}), get=lambda c, p: (aa.append(p), a)[1]):
            try:
                return skland.arknights_annihilation(None)
            except skland.SklandError as e:
                return type(e).__name__
    check("Skland HTTP 403/503 + sign/skew + sync guard + arknights_uid/annihilation",
          ("10001" in s403 and "操作失败，请稍后重试" in s403 and "403" in s403, rhtml, (ok503, n503), n403,
           (sn0, sn37, snm), h0["sign"] == exp(fts, "DID-1"), (h0["cred"], h0["platform"], h0["vName"], h0["timestamp"], h0["dId"], "Skland" in h0["User-Agent"]),
           (h60["timestamp"], h60["sign"] == exp(fts + 60, "DID-1")), (dc, hb["dId"], hb["sign"] == exp(fts, "")), ho["sign"] != h0["sign"], sg_res,
           (uid_of(apps({"uid": "11", "isDefault": False}, {"uid": "22", "isDefault": True})), uid_of(apps({"uid": "11"})), uid_of(apps({"uid": "11"}, {"uid": "22"})), uid_of(apps())),
           (ann_of({"code": 0, "message": "OK", "data": {"campaign": {"reward": {"current": 1800, "total": 1800}}, "status": {"storeTs": 1794791397}}}), aa[-1],
            ann_of({"code": 10001, "message": "x"}), ann_of({"code": 0, "data": {"campaign": {}}}),
            ann_of({"code": 0, "data": {"campaign": {"reward": {"current": 400, "total": 1800}}}}))),
          (True, "HTTPError", ({"code": 0, "data": {"ok": 1}}, 2), 1, (fts, fts + 37, fts - 12), True, ("CRED-abc", "3", "1.0.0", str(fts), "DID-1", True),
           (str(fts + 60), True), ([], "", True), True, [(True, True), (True, True)],
           ("22", "11", "SklandError", "SklandError"),
           ({"current": 1800, "total": 1800, "store_ts": 1794791397}, "/api/v1/game/player/info?uid=22", "SklandError", "SklandError", {"current": 400, "total": 1800, "store_ts": 0})))


# ------------------------------------------------------------ 8. Needtable trims / build / essence / fallback

def _part_needtable_build_and_trims():
    """Needtable trim_* helpers, overseas/local guards, full builds (0918/1014/1015), essence, #197 fallback."""
    from ark_relay.features import needtable as bnt

    # 15 trim_* helpers + RulesSource URL/local/JSONC guards
    check("needtable trim_* 15 helpers",
          (bnt.trim_catalog({"catalog": [{"typeSub": [{"name": "干员", "filterTagTree": [{"id": bnt.WEAPON_TAG_GROUP, "children": [{"id": "1", "name": "长柄"}]}, {"id": "x", "children": [{"id": "9", "name": "无关"}]}], "items": [{"itemId": "100", "name": "明河", "publishedAtTs": 5, "cover": "u", "brief": {"dotType": 2, "subTypeList": [{"id": "1"}], "desc": "长"}}]}, {"name": "物品", "items": [{"itemId": "7", "name": "折金票", "cover": "u", "brief": {}}]}]}]})["catalog"][0]["typeSub"],
           bnt.trim_wiki_item({"item": {"itemId": "2", "name": "X", "publishedAtTs": 3, "cover": "u", "document": {"a": [{"label": "上线时间", "value": "2026-11-05"}, {"label": "类型", "value": "材料"}, {"label": "主要获取方式", "value": "采集"}, {"label": "别的", "value": "丢"}]}}}),
           bnt.trim_wiki_doc({"item": {"itemId": "5", "name": "D", "document": {"chapterGroup": [{"title": "武器信息", "widgets": [{"id": "w1", "title": "突破", "extra": 1}]}], "widgetCommonMap": {"w1": {"tabDataMap": {"t": {"content": "d1"}, "e": {"content": ""}}}, "w2": {"tabDataMap": {}}}, "documentMap": {"d1": {"blockMap": {"b": {"text": {"inlineElements": [{"kind": "entry", "entry": {"id": 42, "count": "3", "showType": "card-big"}}, {"kind": "entry", "entry": {"id": 43, "count": "1", "showType": "inline"}}, {"kind": "text", "text": "说明"}]}}}}, "d2": {"blockMap": {"b": {"text": {"inlineElements": []}}}}}}}}),
           bnt.trim_search_chars({"chars": [{"id": "a", "name": "N", "rarity": 6, "weaponType": 2, "x": 1}]}),
           bnt.trim_search_weapons({"weapons": [{"id": "w", "name": "唤月", "x": 1}]}),
           bnt.trim_rules({"chars": [{"id": "a", "talents": [1], "levels": [2]}], "weaponLevelRules": [3]}),
           bnt.trim_foresight({"c1": {"rarity": 6, "weaponIds": ["w"], "stageMaterials": {"1": ["a"], "4": ["d"], "3": ["c"]}, "x": 1}, "c2": {"stageMaterials": {}}}),
           bnt.trim_item_names({"iconRecognition.name.item_gold": "折金票", "iconRecognition.name.other": "x", "ui.ok": "好"}),
           bnt.trim_wiki_origin({"item": {"itemId": "9", "name": "O", "document": {"chapterGroup": [{"title": bnt.ORIGIN_CHAPTER, "widgets": [{"id": "w"}]}, {"title": "别的", "widgets": [{"id": "v"}]}], "widgetCommonMap": {"w": {"tabDataMap": {"t": {"content": "c"}}}, "v": {"tabDataMap": {"t": {"content": "z"}}}}, "documentMap": {"c": {"blockIds": ["b2", "b1"], "blockMap": {"b1": {"text": "采集：", "children": [{"text": "四号谷地"}]}, "b2": {"text": "  "}}}, "z": {"blockMap": {"b": {"text": "不要"}}}}}}}),
           bnt.trim_essence_weapons({"wpn_claym_0018": {"internal_id": "wpn_claym_0018", "weapon_type": "Claymores", "rarity": 6, "icon_path": "x.png", "skill_ids": ["a"], "names": {"CN": "玉中身", "EN": "Jade"}, "skills": {"CN": ["智识提升·大", "寒冷伤害提升·大", "效益·落墨添彩"]}, "foresight": True}}),
           bnt.trim_essence_pools({"slot1": [{"cn": "智识", "tc": "智識", "id": 5}], "slot2": [{"cn": "寒冷", "id": 1}], "slot3": [{"cn": "效益", "id": 7}]}),
           bnt.trim_essence_locations([{"name": "重度能量淤积点·枢纽区", "slot2_ids": [2, 1], "slot3_ids": [7], "slot2": [{"cn": "攻击"}]}]),
           bnt.trim_essence_matcher({"data_version": "2026-10-08 08:40:17 UTC", "similarWordMap": {"进": "迸"}}),
           bnt.trim_essence_target({"option": {"AutoEssenceWeaponTypeClaymore": {"type": "switch", "cases": [{"name": "Yes"}]}, "AutoEssenceWeaponsClaymore": {"type": "checkbox", "cases": [{"name": "wpn_claym_0018", "label": "$w"}]}}}),
           bnt.trim_essence_names({"option.AutoEssenceSkill.s2_6": "源石技艺提升", "option.AutoEssenceMenu.label": "模式"})),
          ([{"name": "干员", "weaponTags": {"1": "长柄"}, "items": [{"itemId": "100", "name": "明河", "publishedAtTs": 5, "brief": {"dotType": 2, "subTypeList": [{"id": "1"}]}}]}, {"name": "物品", "items": [{"itemId": "7", "name": "折金票"}]}],
           {"item": {"itemId": "2", "name": "X", "publishedAtTs": 3, "attrs": {"上线时间": "2026-11-05", "类型": "材料", "主要获取方式": "采集"}}},
           {"item": {"itemId": "5", "name": "D", "document": {"chapterGroup": [{"title": "武器信息", "widgets": [{"id": "w1", "title": "突破"}]}], "widgetCommonMap": {"w1": {"tabDataMap": {"t": {"content": "d1"}}}}, "documentMap": {"d1": {"cards": [{"id": "42", "count": 3}]}}}}},
           {"chars": [{"id": "a", "name": "N", "rarity": 6, "weaponType": 2}]}, {"weapons": [{"id": "w", "name": "唤月"}]},
           {"chars": [{"id": "a", "levels": [2]}], "weaponLevelRules": [3]},
           {"c1": {"charId": "c1", "rarity": 6, "weaponIds": ["w"], "stageMaterials": {"4": ["d"]}}, "c2": {"charId": "c2", "rarity": None, "weaponIds": [], "stageMaterials": {}}},
           {"item_gold": "折金票"}, {"itemId": "9", "name": "O", "lines": ["采集：四号谷地"]},
           {"wpn_claym_0018": {"name": "玉中身", "skills": ["智识提升·大", "寒冷伤害提升·大", "效益·落墨添彩"], "type": "Claymores", "rarity": 6}},
           {"slot1": [{"id": 5, "cn": "智识"}], "slot2": [{"id": 1, "cn": "寒冷"}], "slot3": [{"id": 7, "cn": "效益"}]},
           [{"name": "重度能量淤积点·枢纽区", "slot2_ids": [2, 1], "slot3_ids": [7]}],
           {"data_version": "2026-10-08 08:40:17 UTC"}, {"AutoEssenceWeaponsClaymore": ["wpn_claym_0018"]}, {"s2_6": "源石技艺提升"}))

    tried: list[str] = []
    with patched(bnt.urllib.request, urlopen=lambda req, timeout=None: (tried.append(req.full_url), Body('{"iconRecognition.name.item_gold":"折金票"}'.encode()))[1]):
        su = bnt.RulesSource.__new__(bnt.RulesSource); su.offline, su._store, su._memo = None, (lambda n, d: None), {}
        ov_blk = sum(1 for i, u in enumerate(("https://raw.githubusercontent.com/MaaEnd/MaaEnd/v2/assets/locales/interface/zh_cn.json",
                     "https://cdn.jsdelivr.net/gh/MaaEnd/MaaEnd@v2/assets/locales/interface/zh_cn.json",
                     "https://gh-proxy.com/https://raw.githubusercontent.com/x/y/z.json"))
                     if error_of(lambda u=u, i=i: su.get_url(f"b-{i}", u, bnt.trim_item_names), ValueError) is not None)
        nb_dom = len(tried)
        dom1, dom2 = su.get_url("d", "https://ef.yituliu.cn/api/x.json", bnt.trim_item_names), su.get_url("d", "https://ef.yituliu.cn/api/x.json", bnt.trim_item_names)
        dl = tmpdir("nt-loc-"); (dl / "assets" / "locales" / "interface").mkdir(parents=True); (dl / "data" / "EssenceFilter").mkdir(parents=True)
        (dl / "assets" / "locales" / "interface" / "zh_cn.json").write_text('{"iconRecognition.name.item_gold":"折金票"}', encoding="utf-8")
        (dl / "data" / "EssenceFilter" / "matcher_config.json").write_text('{\n  // c\n  "data_version": "installed-1",\n}\n', encoding="utf-8")
        sl = bnt.RulesSource.__new__(bnt.RulesSource); sl.offline, sl.save, sl._store, sl._memo, sl.maaend_dir, sl.maaend_from = None, None, (lambda n, d: None), {}, dl, {}
        lzh = sl.get_url("client-item-names", bnt.ITEM_NAMES_URL, bnt.trim_item_names)
        sl.get_url = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net"))
        lmc = sl.get_maaend(bnt.ESSENCE_MATCHER, bnt.trim_essence_matcher)
    check("RulesSource overseas block + domestic cache + local zh_cn & JSONC MaaEnd",
          (ov_blk, nb_dom, dom1, dom2, len(tried), lzh, lmc, sl.maaend_from),
          (3, 0, {"item_gold": "折金票"}, {"item_gold": "折金票"}, 1, {"item_gold": "折金票"}, {"data_version": "installed-1"}, {"maaend-essence-matcher": "游戏机上装着的 MaaEnd"}))

    # Full build on 09-18 (提弗洛斯 + 寒夜幽影 + 噗切娜 5* preview)
    fix, today = fx_root() / "skland-endfield", "2026-09-18"
    src = bnt.RulesSource(fix, None)
    ops, fives, wps = bnt.wiki_entries(src, "干员", "6"), bnt.wiki_entries(src, "干员", "5"), bnt.wiki_entries(src, "武器", "6")
    top, ranked = bnt.newest(ops); ftop, ranked5 = bnt.newest(fives); sig = bnt.signature_weapon(wps, top, "施术单元")
    names, mat = bnt.wiki_item_names(src), bnt.material_table(src.get("material-list", "", ""))
    rule, wrule = src.get("rules-char-9de117d5969945ecfdbd70dac3a632e6", "", ""), src.get("rules-weapon-4e7f3757fd7c98a1262bf4bca8fd9d83", "", "")
    need, gold = bnt.char_need(rule); wneed, wgold = bnt.weapon_need(wrule)
    cards = bnt.material_cards(src.get("wiki-doc-2116", "", ""), bnt.OP_CHAPTER, bnt.OP_WIDGETS, names)
    wcards = bnt.material_cards(src.get("wiki-doc-2118", "", ""), bnt.WP_CHAPTER, bnt.WP_WIDGETS, names)
    g = bnt.build(src, "fixture", today)["games"][0]; rows = {r["name"]: r for r in g["rows"]}; st = g["standards"][0]
    typh = {"协议棱柱组": 472, "协议棱柱": 328, "协议圆盘组": 60, "协议圆盘": 33, "存续的痕迹": 24, "纯晶多齿叶": 16, "至晶多齿叶": 16,
            "晶化多齿叶": 12, "重红柱状菌": 5, "中红柱状菌": 5, "轻红柱状菌": 3, "D96钢样品四": 116, "快子遴捡晶格": 20, "红矛叶": 84, "塔罗斯菌": 8, "干员经验": 1_792_290}
    wpn = {"重型强固模具": 50, "强固模具": 23, "中黯石": 5, "重黯石": 5, "轻黯石": 3, "协议纹石": 8, "武器经验": 2_524_080}
    use = {"协议圆盘组": "干员精英化", "协议圆盘": "干员精英化", "重红柱状菌": "干员精英化", "中红柱状菌": "干员精英化", "轻红柱状菌": "干员精英化",
           "快子遴捡晶格": "干员精英化", "塔罗斯菌": "干员精英化", "协议棱柱": "干员技能升级", "纯晶多齿叶": "干员技能升级", "至晶多齿叶": "干员技能升级",
           "晶化多齿叶": "干员技能升级", "存续的痕迹": "干员技能专精", "D96钢样品四": "干员技能专精", "红矛叶": "干员技能专精", "干员经验": "干员等级提升",
           "武器经验": "武器等级提升", "协议棱柱组": "多处共用", "象限拟合液": "多处共用", "折金票": "多处共用",
           **{k: "武器突破" for k in ("重型强固模具", "强固模具", "中黯石", "重黯石", "轻黯石", "协议纹石")}}
    unused = ["三相纳米片", "超距辉映管", "受蚀玉化叶", "岩天使叶", "星门菌", "血菌", "武陵石", "燎石"]
    order = [r["name"] for r in g["rows"]]
    check("09-18 build: entries / cards==rules / counts / origins / exp / sections / box / sentinels",
          ((top["name"], top["onlineDate"], ranked[1]["name"], ftop["name"], bnt.parse_online_date("2026年9月2日"), bnt.parse_online_date("")),
           (sig["name"], sorted(w["name"] + "/" + w["obtain"] for w in wps if w["onlineDate"] == "2026-09-02"),
            bnt.signature_weapon(wps, next(o for o in ops if o["name"] == "莱万汀"), "单手剑")["name"], bnt.signature_weapon(wps, top, "手铳")),
           (Counter({k: v for k, v in cards.items() if k != "折金票"}) == Counter({mat[m]["name"]: c for m, c in need.items()}), (cards["折金票"], gold - cards["折金票"]),
            Counter({k: v for k, v in wcards.items() if k != "折金票"}) == Counter({mat[m]["name"]: c for m, c in wneed.items()}), wcards["折金票"] == wgold,
            dict(bnt.material_cards(src.get("wiki-doc-2117", "", ""), bnt.OP_CHAPTER, bnt.OP_WIDGETS, names))),
           (rule["charLevelRules"][-1], bnt.level_totals(rule["charLevelRules"]), bnt.level_totals(rule["weaponLevelRules"]),
            bnt.material_table({"charExpMaterials": {}, "weaponExpMaterials": {}, "materials": {"x": {"name": "D96钢样品四\n", "rarity": {"value": "5"}, "icon": "", "exp": "0"}}})["x"]["name"]),
           (g["game"], g["standard"], st["role"], st["weapon"]["name"], st["sources"], g["groups"], g["sections"], g["lagMinutes"], g["rows"] == st["rows"]),
           all((rows[k]["need"], rows[k]["group"], rows[k]["owner"]) == (v, use[k], "干员") for k, v in typh.items()),
           all((rows[k]["need"], rows[k]["group"], rows[k]["owner"]) == (v, use[k], "专武") for k, v in wpn.items()),
           all((rows[k]["need"], rows[k]["group"], rows[k]["note"]) == (0, None, "提弗洛斯 的满练不用它") for k in unused),
           ((rows["象限拟合液"]["need"], rows["象限拟合液"]["note"], rows["折金票"]["need"], rows["折金票"]["note"]),
            {n: rows[n]["uses"] for n in ("协议棱柱组", "象限拟合液")}),
           (g["originMissing"], len(g["rows"]), len([r for r in g["rows"] if (r.get("origin") or {}).get("kind") == "采集物"]),
            rows["高阶培养自选箱Ⅰ"]["origin"]["kind"], any("因人而异" in json.dumps(r, ensure_ascii=False) for r in g["rows"]),
            all(len(r["origin"]["采集"] + r["origin"]["理智关卡"] + r["origin"]["其它"]) == len(set(r["origin"]["采集"] + r["origin"]["理智关卡"] + r["origin"]["其它"])) for r in g["rows"] if r.get("origin"))),
           ({r["name"]: (r["exp"], r["sumInto"]) for r in g["rows"] if r.get("sumInto")},
            [r["name"] for r in g["rows"] if r["section"] == "高阶素材"], [r["name"] for r in g["rows"] if r["section"] == "经验与货币"],
            (g["box"]["id"], g["box"]["name"], g["box"]["per"], g["box"]["pickNames"], rows["高阶培养自选箱Ⅰ"]["need"]),
            order.index("协议圆盘组") < order.index("协议棱柱") < order.index("D96钢样品四") < order.index("干员经验") < order.index("重型强固模具") < order.index("武器经验") < order.index("协议棱柱组") < order.index("三相纳米片") < order.index("高级认知载体"))),
          (("提弗洛斯", "2026-09-02", "梨诺", "噗切娜", "2026-09-02", ""),
           ("寒夜幽影", ["寒夜幽影/武库交易所·限时特卖", "苦难的尽头/协议通行证·武器补给"], "熔铸火焰", None),
           (True, (814_900, 26_100), True, True, {}),
           ({"level": 90, "gold": "-1", "exp": "-1"}, (385_420, 1_792_290), (341_390, 2_524_080), "D96钢样品四"),
           ("终末地", "9de117d5969945ecfdbd70dac3a632e6", "current", "寒夜幽影", {"need": bnt.SRC_CALC, "weapon": bnt.SRC_CALC, "levels": bnt.SRC_CALC},
            ["干员精英化", "干员技能升级", "干员技能专精", "干员等级提升", "武器突破", "武器等级提升", "多处共用"],
            ["通用", "高阶素材", "采集", "经验与货币"], 30, True),
           True, True, True,
           ((132, "干员 116 + 专武 16", 1_693_510, "干员 1,226,420 + 专武 467,090"),
            {"协议棱柱组": [{"use": "干员技能升级", "need": 116}, {"use": "干员技能专精", "need": 356}], "象限拟合液": [{"use": "干员技能专精", "need": 116}, {"use": "武器突破", "need": 16}]}),
           ([], 42, 18, "其它来源", False, True),
           ({"高级认知载体": (10000, "exp:char"), "初级认知载体": (1000, "exp:char"), "高级作战记录": (10000, "exp:char"), "中级作战记录": (1000, "exp:char"),
             "初级作战记录": (200, "exp:char"), "武器检查套组": (10000, "exp:weapon"), "武器检查装置": (1000, "exp:weapon"), "武器检查单元": (200, "exp:weapon")},
            ["快子遴捡晶格", "D96钢样品四", "象限拟合液", "三相纳米片", "超距辉映管", "高阶培养自选箱Ⅰ"], ["干员经验", "武器经验", "折金票"],
            ("e55ebf79deddbe781f2a33fb65fd7c61", "高阶培养自选箱Ⅰ", 2, ["超距辉映管", "D96钢样品四", "快子遴捡晶格", "象限拟合液", "三相纳米片"], None), True)))

    # 5* preview 噗切娜 + 10-14 foresight + 10-15 dual standards & essence + #197 multi-level fallback
    g5 = bnt.build(src, "fixture", today, char_name="噗切娜", rarity="5")["games"][0]
    r5, s5 = {r["name"]: r for r in g5["rows"]}, g5["standards"][0]
    purr = {"超距辉映管": 116, "三相纳米片": 116, "D96钢样品四": 20, "岩天使叶": 84, "塔罗斯菌": 8, "协议圆盘组": 60, "协议圆盘": 33, "存续的痕迹": 24, "纯晶多齿叶": 16, "至晶多齿叶": 16, "晶化多齿叶": 12, "协议棱柱组": 562, "协议棱柱": 461}
    src14 = bnt.RulesSource(fx_root() / "skland-endfield-1014", None)
    t14 = bnt.make(src14, char_name="明河"); g14 = t14["games"][0]; r14 = {r["name"]: r for r in g14["rows"]}
    fs14, calc14, mat14 = src14.get_url("client-foresight", "", None), {c["id"] for c in src14.get("search-chars", "", "")["chars"]}, bnt.material_table(src14.get("material-list", "", ""))
    fix15 = fx_root() / "skland-endfield-1015"; src15 = bnt.RulesSource(fix15, None)
    t15 = bnt.make(src15); g15 = t15["games"][0]; cur15, nxt15 = g15["standards"]
    ess1, ess2 = cur15["weapon"]["essence"], nxt15["weapon"]["essence"]
    p15, n15, ess_old = src15.get_maaend(bnt.ESSENCE_POOLS), src15.get_maaend(bnt.ESSENCE_NAMES), bnt.make(src)["games"][0]["standards"][0]["weapon"]["essence"]
    class NoFS(bnt.RulesSource):
        def get_url(self, name, url, trim=None, loads=json.loads):
            if name == "client-foresight": raise RuntimeError("preview table unreachable")
            return super().get_url(name, url, trim, loads)
    t15b = bnt.make(NoFS(fix15, None))
    # caveat：预览表来的标准单给口径字段（App 不再剥脚注括号），计算器来的为空，脚注原文不变
    CAV = "上线前按客户端预览表，棱柱和折金票含天赋树"
    check("needtable caveat field: preview standard has it, calculator standard empty, footnote unchanged",
          (s5["caveat"], g5["caveat"], g5["footnote"].endswith(f"（{CAV}）"), nxt15["caveat"], cur15["caveat"], g15["caveat"],
           cur15["footnote"].endswith("）（"), "caveat" in g15),
          (CAV, CAV, True, CAV if nxt15["sources"]["need"] == bnt.SRC_FORESIGHT else "", "", "", False, True))
    check("preview 噗切娜 + 10-14 foresight + 10-15 dual standards & essence",
          ([(w, r) for w, r, _, _ in bnt.pick_standards(ranked5, today, "5")],
           (s5["name"], s5["status"], s5["role"], s5["sources"]["foresightCharId"], s5["weapon"]["status"]),
           all((r5[k]["need"], r5[k]["group"]) == (v, "干员养成") for k, v in purr.items()),
           (r5["协议棱柱"]["note"], g5["footnote"].endswith("（上线前按客户端预览表，棱柱和折金票含天赋树）"), r5["快子遴捡晶格"]["need"]),
           (g14["standards"][0]["sources"]["foresightCharId"], g14["standards"][0]["weapon"]["name"], t14["built"],
            {n: r14[n]["need"] for n in ("协议棱柱组", "协议棱柱", "象限拟合液", "三相纳米片", "红矛叶")},
            bnt.foresight_entry(fs14, "6", calc14, "单手剑", "明河")["charId"], bnt.foresight_entry(fs14, "6", calc14, "双手剑", "祀")["charId"],
            raised(lambda: bnt.foresight_entry(fs14, "6", calc14, "", "某人"), RuntimeError),
            bnt.foresight_names(fs14["chr_0037_minghe"], src14.get_url("client-item-names", "", None), mat14).get("item_char_skill_specialize_6")),
           ([(x["name"], x["role"], x["status"], x["releasedAt"]) for x in g15["standards"]], g15["standard"] == cur15["charId"] and g15["rows"] is cur15["rows"],
            (cur15["weapon"]["name"], nxt15["weapon"]["name"], nxt15["groups"]),
            ([(x["slot"], x["id"], x["name"]) for x in ess1["terms"]], ess1["code"], [x["name"] for x in ess1["points"]], ess1["inMaaEndTarget"], ess1["dataVersion"]),
            ([x["name"] for x in ess2["terms"]], [x["name"] for x in ess2["points"]]),
            ([x["name"] for x in bnt.essence_terms(["力量提升·中", "源石技艺强度提升·中", "残暴·千秋旧土"], p15, n15)],
             [x["id"] + x["name"] for x in bnt.essence_terms(["智识提升·小", "法术提升·小", "昂扬·远途起始"], p15, n15)],
             bnt.essence_terms(["敏捷提升·大", "终结技充能效率提升·大", "迸发·x"], p15, n15)[1]["id"],
             bnt.essence_terms(["智识提升·大", "不存在的词条·大", "效益·x"], p15, n15)),
            (ess_old["terms"], ess_old["reason"].startswith("读不到 MaaEnd 的基质数据"), bnt.essence_advice(src15, "不存在的武器")["reason"]),
            ([x["name"] for x in t15b["games"][0]["standards"]], t15b["games"][0]["coverage"]["nextError"],
             "下一位没建成" in bnt.summary(t15b), all(w in bnt.summary(t15) for w in ("祀", "玉中身", "下一位 明河", "智识提升/寒冷伤害提升/效益"))))),
          ([(next(e["name"] for e in ranked5 if e["onlineDate"] <= today), "current"), ("噗切娜", "next")],
           ("噗切娜", "未实装", "named", "chr_0038_purrche", "待定"), True, ("预览表的数含天赋树", True, 0),
           ("chr_0037_minghe", "唤月", "2026-10-14 03:36 UTC+8", {"协议棱柱组": 562, "协议棱柱": 461, "象限拟合液": 116, "三相纳米片": 20, "红矛叶": 84},
            "chr_0037_minghe", "chr_0036_jsspsi", "RuntimeError", "跃迁浆体涂片"),
           ([("祀", "current", "已实装", "2026-10-15"), ("明河", "next", "未实装", "2026-11-05")], True,
            ("玉中身", "唤月", ["干员养成", "武器养成", "多处共用"]),
            ([("基础属性", "s1_5", "智识提升"), ("附加属性", "s2_1", "寒冷伤害提升"), ("技能属性", "s3_7", "效益")], "wpn_claym_0018",
             ["枢纽区", "源石研究园", "矿脉源区", "藏剑谷", "应龙关"], True, "2026-10-08 08:40:17 UTC"),
            (["意志提升", "攻击提升", "附术"], ["源石研究园", "供能高地", "首墩", "应龙关"]),
            (["力量提升", "源石技艺提升", "残暴"], ["s1_5智识提升", "s2_5法术伤害提升", "s3_8昂扬"], "s2_11", None),
            (None, True, "MaaEnd 的基质数据（数据版本 2026-10-08 08:40:17 UTC）里还没有不存在的武器"),
            (["祀"], "明河：RuntimeError: preview table unreachable", True, True))))

    rk_p = [{"name": "小刻", "onlineDate": "2026-11-25", "dotType": "label_type_preview"}, {"name": "明河", "onlineDate": "2026-11-05", "dotType": "label_type_up"}]
    rk_l = [{"name": "小刻", "onlineDate": "2026-11-25", "dotType": "label_type_up"}, {"name": "明河", "onlineDate": "2026-11-05", "dotType": ""}]
    class EmptyFS(bnt.RulesSource):
        def get_url(self, name, url, trim=None, loads=json.loads): return {} if name == "client-foresight" else super().get_url(name, url, trim, loads)
    class MultiLag(EmptyFS):
        def get(self, name, path, query="", trim=None):
            if name == "wiki-item-9999": return {"item": {"itemId": "9999", "name": "新干员甲", "publishedAtTs": 9999999999, "attrs": {"上线时间": "2026年11月20日", "主要获取方式": "干员寻访·特许寻访"}}}
            if name == "wiki-doc-9999": return {"item": {"itemId": "9999", "name": "新干员甲", "document": {}}}
            data = super().get(name, path, query, trim)
            if name == "wiki-catalog":
                data = json.loads(json.dumps(data))
                for sub in data["catalog"][0]["typeSub"]:
                    if sub["name"] == "干员":
                        for it in sub["items"]:
                            if it["name"] == "明河": it["brief"]["dotType"] = "label_type_up"
                        sub["items"].append({"itemId": "9999", "name": "新干员甲", "publishedAtTs": 9999999999, "brief": {"dotType": "label_type_up", "subTypeList": [{"subTypeId": "10000", "value": "10006"}]}})
            return data
    class NonUnpub(MultiLag):
        def get(self, name, path, query="", trim=None):
            if name.startswith("wiki-doc-") and name != "wiki-doc-9999": raise OSError("network broken on second candidate")
            return super().get(name, path, query, trim)
    class AllUnpub(MultiLag):
        def get(self, name, path, query="", trim=None):
            if name == "search-chars": return {"chars": []}
            if name.startswith("wiki-doc-"): return {"item": {"document": {}}}
            return super().get(name, path, query, trim)
    gp, gl, gm = (bnt.build(cls(fix15, None), "fixture", dt)["games"][0] for cls, dt in ((EmptyFS, "2026-11-05"), (EmptyFS, "2026-11-06"), (MultiLag, "2026-11-25")))
    check("#197 preview guard + multi-level fallback + explicit --char & real error",
          ([(w, r) for w, r, _, _ in bnt.pick_standards(rk_p, "2026-11-25", "6")],
           (bnt._is_released(rk_p[0], "2026-11-26"), [(w, r) for w, r, _, _ in bnt.pick_standards(rk_p, "2026-11-26", "6")]),
           [(w, r) for w, r, _, _ in bnt.pick_standards(rk_l, "2026-11-25", "6")],
           ([x["name"] for x in gp["standards"]], gp["coverage"]["nextError"].startswith("明河：RuntimeError:")),
           ([x["name"] for x in gl["standards"]], gl["coverage"]["nextError"].startswith("明河：RuntimeError:")),
           raised(lambda: bnt.build(EmptyFS(fix15, None), "fixture", "2026-11-06", char_name="明河"), RuntimeError),
           ([x["name"] for x in gm["standards"]], "新干员甲" in gm["coverage"]["nextError"] and "明河" in gm["coverage"]["nextError"]),
           "network broken" in str(error_of(lambda: bnt.build(NonUnpub(fix15, None), "fixture", "2026-11-25"), OSError)),
           "新干员甲" in str(error_of(lambda: bnt.build(AllUnpub(fix15, None), "fixture", "2026-11-25"), RuntimeError))),
          ([("明河", "current"), ("小刻", "next")], (False, [("明河", "current"), ("小刻", "next")]), [("小刻", "current")],
           (["祀"], True), (["祀"], True), "RuntimeError", (["祀"], True), True, True))


# ------------------------------------------------------------ 9. Needtable publish & scheduling

def _part_needtable_publish():
    """Needtable COS publishing, daily scheduling, D210 alerting, recovery, disk-full cap, concurrency."""
    from ark_relay.core import engine, statestore as techlog
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import needtable
    from ark_relay.features.phone import Mailbox, state_key

    fix15 = fx_root() / "skland-endfield-1015"
    d1, d2, d3, d4, d5 = (D(2026, 10, day, 9, tzinfo=SERVER_TZ) for day in range(14, 19))
    mins = lambda m, base=d1: base + timedelta(minutes=m)  # noqa: E731
    def cfg(topic="ark-test-topic", token="test-token"):
        sd = tmpdir() / "state"; sd.mkdir()
        return SimpleNamespace(state_dir=sd, phone_topic=topic, skland_token=token)
    def reds(c):
        try:
            return [t for _, t in techlog.unhandled(techlog.path_for("2026-10-14", c.state_dir).read_text(encoding="utf-8"))]
        except OSError:
            return []
    m_ok, m_bad = (lambda: needtable.make(needtable.RulesSource(fix15, None))), (lambda: (_ for _ in ()).throw(RuntimeError("明河: cannot pick hers")))
    puts: list = []
    p_ok = lambda cos, key, data, to: (puts.append((cos, key, data, to)), None)[1]  # noqa: E731

    with cap_logs(needtable.log) as cap:
        c1, c2, started, wired = cfg(), cfg(), [], []
        due0, ok1 = needtable.due(c1.state_dir, "2026-10-14"), needtable.refresh(c1, d1, make=m_ok, cos="COS", put=p_ok)
        tbl = json.loads(puts[0][2].decode())
        needtable._running.clear()
        s1 = needtable.step(c2, d1, start=started.append); started[0]()
        with patched(needtable, step=wired.append):
            engine.Engine._need_table(SimpleNamespace(cfg=c2))
        check("key / publish / public default / step / Engine._need_table",
              (needtable.need_key("ark-test-topic"), needtable.need_key(" Ark-Test-Topic ") == state_key("ark-test-topic")[:-5] + ".need.json",
               due0, ok1, (puts[0][0], puts[0][1], puts[0][3]), ([x["name"] for x in tbl["games"][0]["standards"]], tbl["built"]),
               inspect.signature(needtable.cos_put).parameters["public"].default,
               needtable.due(c1.state_dir, "2026-10-14"), needtable.due(c1.state_dir, "2026-10-15"), cap.warnings(),
               (s1, needtable.due(c2.state_dir, "2026-10-14"), needtable.step(c2, d1, start=started.append), needtable.step(c2, d2, start=started.append)), wired == [c2]),
              ("state/d980719e5e0b17d6d61cc31f7b36a714.need.json", True, True, True, ("COS", needtable.need_key("ark-test-topic"), Mailbox.COS_TIMEOUT),
               (["祀", "明河"], "2026-10-15 16:05 UTC+8"), True, False, True, [], (True, False, False, True), True))

        cap.clear(); puts.clear(); c3, c3b = cfg(), cfg()
        f1 = needtable.refresh(c3, d1, make=m_bad, cos="COS", put=p_ok)
        w1 = [(r.levelname, "cannot pick hers" in r.getMessage()) for r in cap.recs if r.levelno > logging.DEBUG]
        b_due = (needtable.due(c3.state_dir, "2026-10-14", mins(10)), needtable.due(c3.state_dir, "2026-10-14", mins(31)))
        cap.clear()
        f2 = needtable.refresh(c3, mins(31), make=m_bad, cos="COS", put=p_ok)
        w2 = [(r.levelname, "2 次" in r.getMessage() and "cannot pick hers" in r.getMessage() and "Traceback" not in r.getMessage()) for r in cap.recs if r.levelno > logging.DEBUG]
        cap.clear()
        f403 = needtable.refresh(c3b, d1, make=m_ok, cos="COS", put=lambda *a: "回 403")
        w403 = [(r.levelname, "回 403" in r.getMessage()) for r in cap.recs if r.levelno > logging.DEBUG]
        check("D210 failures + backoff + COS put failure",
              (f1, puts, w1, ["cannot pick hers" in t for t in reds(c3)], b_due, f2, w2,
               needtable.due(c3.state_dir, "2026-10-14", mins(240)), needtable.due(c3.state_dir, "2026-10-15", d2),
               f403, w403, ["回 403" in t for t in reds(c3b)]),
              (False, [], [("WARNING", True)], [True, True], (False, True), False, [("WARNING", True)], False, True, False, [("WARNING", True)], [True]))

        def fail_day(c, day, tries=2):
            for i in range(tries): needtable.refresh(c, mins(31 * i, day), make=m_bad, cos="COS", put=p_ok)
        c5, c6, c7, c7b = cfg(), cfg(), cfg(), cfg()
        cap.clear(); fail_day(c5, d1); fail_day(c5, d2); fail_day(c5, d3); nw6 = len(cap.warnings())
        cap.clear(); ok4 = needtable.refresh(c5, d4, make=m_ok, cos="COS", put=p_ok)
        r4 = (cap.warnings(), any("3 天" in r.getMessage() for r in cap.recs if r.levelno == logging.INFO))
        cap.clear(); needtable.refresh(c5, d5, make=m_ok, cos="COS", put=p_ok); wd5 = cap.warnings()
        needtable.refresh(c6, d1, make=m_bad, cos="COS", put=p_ok); cap.clear()
        ok_s = needtable.refresh(c6, mins(31), make=m_ok, cos="COS", put=p_ok)
        rs = (cap.warnings(), any("cannot pick hers" in r.getMessage() and "天没算成" not in r.getMessage() for r in cap.recs if r.levelno == logging.INFO))
        cap.clear(); fail_day(c7, d1, 1); fail_day(c7, d2, 1); ws1 = ["2 次" in m for m in cap.warnings()]
        cap.clear(); needtable.refresh(c7, mins(31, d2), make=m_bad, cos="COS", put=p_ok); ws2 = ["3 次" in m for m in cap.warnings()]
        fail_day(c7b, d1); cap.clear(); needtable.refresh(c7b, d2, make=m_ok, cos="COS", put=p_ok)
        r1d = (cap.warnings(), any("1 天" in r.getMessage() for r in cap.recs if r.levelno == logging.INFO))
        check("multi-day streak & INFO recovery", (nw6, ok4, r4, wd5, ok_s, rs, ws1, ws2, r1d),
              (6, True, ([], True), [], True, ([], True), [False, True], [True], ([], True)))

        cap.clear(); puts.clear()
        c8, c10, c11, called = cfg(token=""), cfg(topic=""), cfg(), []
        c11.cos_secret_id = ""
        r_cfg = (needtable.refresh(c8, d1, make=lambda: called.append(1) or m_ok(), cos="COS", put=p_ok),
                 needtable.refresh(c10, d1, make=m_ok, cos="COS", put=p_ok),
                 needtable.refresh(c11, d1, make=m_ok, put=p_ok), len(called), len(puts),
                 {r.levelname for r in cap.recs}, needtable.due(c8.state_dir, "2026-10-14", mins(240)))
        needtable._running.clear(); c9, starts, seen_lt = cfg(), [], {}
        with patched(needtable, atomic_write_text=lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))):
            for m in (0, 5, 31, 40, 62, 180, 360, 840): needtable.step(c9, mins(m), start=lambda fn: (starts.append(1), fn()))
            nd1 = len(starts); needtable.step(c9, d2, start=lambda fn: (starts.append(1), fn())); nd2 = len(starts)
        with patched(needtable, make=lambda s, **k: {"src": s}, RulesSource=lambda o, sv, token="", maaend_dir=None: seen_lt.update(token=token, maaend_dir=maaend_dir) or "SRC"):
            glt = needtable._live_table(SimpleNamespace(skland_token="tok", maaend_dir=Path("D:/ark/maaend")))
        needtable._running.clear(); cr, ev = cfg(), threading.Event()
        with patched(needtable, refresh=lambda c, now=None: (ev.set(), False)[1]):
            with needtable._lock:
                t = threading.Thread(target=needtable._run, args=(cr, d1), daemon=True); t.start()
                waited = ev.wait(2.0); t.join(0.05); lck = (t.is_alive(), "ended" in needtable._running)
            t.join(2.0); aft = (t.is_alive(), needtable._running.get("ended"))
        needtable._running.clear()
        check("missing config / disk-full cap / _live_table / _lock concurrency",
              (r_cfg, (nd1, nd2), (glt, seen_lt), (waited, lck, aft)),
              ((False, False, False, 0, 0, {"INFO"}, False), (2, 3), ({"src": "SRC"}, {"token": "tok", "maaend_dir": Path("D:/ark/maaend")}), (True, (True, False), (False, d1))))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_render_supervision_and_continuity,
        _part_arknights_banners,
        _part_wuwa_live_and_calendar,
        _part_wuwa_posters_bili_and_history,
        _part_endfield_banners,
        _part_yituliu_domestic_and_event_expiry,
        _part_skland_client,
        _part_needtable_build_and_trims,
        _part_needtable_publish,
    ]))
