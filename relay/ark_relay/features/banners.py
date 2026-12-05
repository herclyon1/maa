"""Countdowns for the three games' new-character banners, and when the next one
starts.

| Game | Source | What it gives |
|------|------|---------|
| Wuthering Waves | Kuro BBS `api.kurobbs.com/wiki/core/homepage/getPage` (no token) | banner name, start/end; character names need a further `getEntryDetail` |
| Wuthering Waves preview | official in-game bulletin `aki-gm-resources-back.aki-game.com` | the **brand-new 5-stars** and banner names for both halves of the version |
| Endfield | Skland `zonai.skland.com/web/v1/wiki/char-pool` | banner name, start/end timestamps; character names need a further `item/info` |
| Endfield preview | official bulletin `game-hub.hypergryph.com/bulletin/v2/aggregate` | the **brand-new operators** and banner names for both halves of the version |
| Arknights | PRTS `卡池一览/限时寻访` | banner name, UP operators, exact start/end |
| Arknights preview | the official site's 「…寻访即将开启」 posts | the next banner, its six-stars and opening time |

Fandom is not used: it follows the global servers, whose banner names, characters
and schedule differ from the CN servers'.

## Only what is published

If nothing can be fetched this returns empty: one line missing from the report beats
having no report.

## Files

This module holds what the three games share (Banner, Trace, render, the fetch
helpers, the Yituliu tables, the history ledger, collect /
opening_tomorrow) and re-exports the game modules' names, so `ark_relay.features.banners.banners.X`
works for all of them: arknights.py, endfield.py, wuwa.py (banners and the two halves
of a version), wuwa_posters.py (version-news posters, OCR, gacha notices) and
wuwa_history.py (past banners, maintenance windows).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import notify as netretry
from ark_relay.core import texts
from ark_relay.core.config import SERVER_TZ, atomic_write_text, read_json_loud  # tests read banners.SERVER_TZ
from ark_relay.features import selfcheck as tape
from ark_relay.features.needtable import (
    ForbiddenOverseasError,
    is_allowed_domestic_url,
    open_domestic_url,
)


log = logging.getLogger("ark.banners")

_UA_PLAIN = "ark-relay/1.0 (https://github.com/herclyon1/maa) Python-urllib/3"
_UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")


@dataclass(frozen=True)
class Banner:
    """One banner. `chars` are the new characters debuting on it; there can be
    more than one.
    """

    game: str
    name: str
    chars: tuple[str, ...]
    # None on a notice that opens 「X版本更新后」; on a running banner only when the
    # official source that put it in the report prints no clock (render says so)
    start: "datetime | None"
    # None on a second source that prints no end (crosscheck), or on a running
    # banner the official sources say closes 「版本更新维护前」 with no time yet
    end: "datetime | None"
    start_note: str = ""        # that wording, when start is None


@dataclass
class Trace:
    """Where every line of the section came from, and what was checked."""

    sources: list[str]
    starts: set
    ends: set
    checks: list[str]
    withheld: list[str]
    # game -> the next banner's published end, printed after its start
    until: dict = field(default_factory=dict)
    # game -> how a start that no source printed was worked out, said on the line
    how: dict = field(default_factory=dict)
    # a source that answered but could not be read (risk control, changed shape),
    # with the raw shape: kept apart from "the source has no such post"
    problems: list = field(default_factory=list)
    # game -> (start, who) of the next banner as render() was given it: the
    # group's 「明天开新卡池」 is built from the same dict (report._announce_banners)
    nexts: dict = field(default_factory=dict)
    # when the section started being built: the machine check (#58) reads the
    # relay's own log lines from here on
    born: float = field(default_factory=time.time)
    # Every new-character banner an official source says is open now, whichever
    # source the report took it from: [game, pool, who, start, end, sources]
    # (machine check #67 holds the report's 当期 lines against it).
    opens: list = field(default_factory=list)
    # The cross-day gate's verdicts (check_continuity): [game, "ok" | "recovered" |
    # "lost", what was announced and what came of it] (machine check #68).
    continuity: "list | None" = None
    # game -> render()'s `notes` (e.g. 鸣潮's 「官方已预告下一版新角色：…」): the group's
    # 「明天开新卡池」 names the UP characters from it when the next banner's own
    # label carries none (「3.8版本第一期」).
    notes: dict = field(default_factory=dict)
    # game -> [(start, who, end)] of further banners opening the same day as the one
    # in `nexts` (Arknights posts a limited and a standard banner for one opening;
    # Endfield's official sources or a 鸣潮 half can name two new characters at once:
    # arknights._arknights, endfield._ef_also, wuwa._wuwa_also): each gets its own
    # 下期 line in render() and its own line in the group's 「明天开新卡池」 and the
    # friend event, never dropped (2026-12-01 user: 「信息严重缺失」).
    also: dict = field(default_factory=dict)

    @classmethod
    def new(cls) -> "Trace":
        return cls([], set(), set(), [], [])

    def src(self, game: str, what: str, where: str, value: str) -> None:
        self.sources.append(f"{game}｜{what}｜{where}｜{value}")

    def opened(self, game: str, pool: str, who: str, start: "datetime | None",
               end: "datetime | None", sources: str) -> None:
        self.opens.append([game, pool, who, f"{start:%Y-%m-%d %H:%M}" if start else None,
                           f"{end:%Y-%m-%d %H:%M}" if end else None, sources])


def _stamps(when: datetime) -> set[str]:
    return {f"{when:%m-%d}", f"{when:%m-%d %H:%M}"}


_VER = re.compile(r"(\d+)\.(\d+)")


def newest_version(entries: "list[tuple[str, str]]") -> str:
    """From [(title, body)], pick the body with the highest version number.

    Near the end of a version the next version's notes are already posted, so
    both exist at once. Only the highest version number is taken, so the next
    version is reported as soon as its notes are published.
    """
    best, best_key = "", (-1, -1)
    for title, body in entries:
        m = _VER.search(title or "")
        key = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        if key >= best_key:
            best, best_key = body, key
    return best


def upcoming(debut: "list[tuple[str, str]]", live: "set[str]"
             ) -> "list[tuple[str, str]]":
    """The bulletin lists the version's banners in order; only the ones after the
    banner currently running have yet to open.

    "Not in live" alone will not do -- the first half of this version has already
    finished, so that character is not in live either, and by that criterion the
    **previous** banner would get reported as the next one.
    """
    idx = max((i for i, (w, _) in enumerate(debut) if w in live), default=None)
    return debut[idx + 1:] if idx is not None else []


# ── Deciding what counts as a debut ────────────────────────────
_RERUN = ("复刻", "Rerun", "rerun")
# Banners that by definition cannot debut a character, excluded by name
# (e.g. 「联合行动23」 features only old operators).
_NOT_DEBUT = ("联合行动", "中坚寻访", "中坚甄选", "概率提升")


def debut_only(banners: list[Banner]) -> list[Banner]:
    """Keep debuts only.

    What is passed in must be the **complete history, sorted by start time**.
    """
    seen: set[str] = set()
    out: list[Banner] = []
    for b in banners:
        skip = any(k in b.name for k in _RERUN + _NOT_DEBUT)
        fresh = tuple(c for c in b.chars if c not in seen)
        seen.update(b.chars)          # record rotating-banner characters too; they are not new
        if skip or not fresh:
            continue
        out.append(Banner(b.game, b.name, fresh, b.start, b.end))
    return out


# Order within the daily report: same as the three run-record blocks above
# (MAA -> Wuthering Waves -> Endfield)
_GAME_ORDER = ("明日方舟", "鸣潮", "终末地")


def _stamp(when: datetime) -> str:
    # Some sources only give a date; inventing a 00:00 would be false precision.
    return f"{when:%m-%d}" if (when.hour, when.minute) == (0, 0) else f"{when:%m-%d %H:%M}"


_DATE_TOKEN = re.compile(r"\d\d-\d\d(?: \d\d:\d\d)?")


def gate_preview(line: str, trace: "Trace") -> str:
    """Why a next-banner line must not go out, or '' when it may.

    Every date in the line has to be one an official source assigned to a
    *start* (an opening time, a maintenance window), or an end when the line
    says 结束 / 换池. 「09-18 03:59 之后开」 - an end dressed up as a start - fails
    here, and so does any date that was worked out rather than read.
    """
    for tok in _DATE_TOKEN.findall(line):
        # a bare MM-DD is also satisfied by an MM-DD HH:MM stamp of the same day
        ok = (tok in trace.starts
              or (("结束" in line or "换池" in line) and tok in trace.ends))
        if not ok:
            return f"日期 {tok} 没有来源把它当作开始时刻"
    return ""


_WHO = re.compile(r"(.*)「([^」]+)」$")
# Kuro closes a banner at 09:59:59 and opens the next at 10:00: one moment.
_SWAP = timedelta(minutes=1)


def running(b: Banner, now: datetime) -> bool:
    """Open at `now`. A start or end that is None on a running banner comes only
    from an official source that says the banner is open (see Banner)."""
    return (b.start is None or b.start <= now) and (b.end is None or now <= b.end)


def split_who(who: str) -> "tuple[str, str]":
    """Split an operator「banner」 string into (operator, banner); a bare name gives (name, "")."""
    m = _WHO.match(who or "")
    return (m.group(1), m.group(2)) if m else (who or "", "")


def _next_line(when: "datetime | None", who: str, swap: bool, note: str = "",
               until: "datetime | None" = None, how: str = "") -> str:
    m = _WHO.match(who)
    chars, pool = (m.group(1), m.group(2)) if m else (who, "")
    if when is not None and how:
        # worked out from a published end (first half closes 09:59, the second
        # opens 10:00): the clock time, and that it was worked out
        at = f"北京 {_stamp(when)} 开（{how}）" + (f" · {_stamp(until)} 结束" if until else "")
    elif swap and until is None:
        # A start taken as "when the running one ends" says so. A start the
        # publisher printed with its own end (the Wuthering Waves version-news poster: 10:00
        # after a 09:59 close) is printed as published instead.
        at = "换池时开"
    elif when is not None and note and (when.hour, when.minute) == (0, 0):
        # a date-only source that names itself (the 鸣潮 version calendar): the date
        # and where it is from, never a clock time
        at = f"{_stamp(when)} 开始（{note}）"
    elif when is not None:
        at = f"北京 {_stamp(when)} 开" + (f" · {_stamp(until)} 结束" if until else "")
    else:
        at = note or "开始时间官方未公布"
    return "· 下期：" + " · ".join(x for x in (pool, chars, at) if x)


def render(banners: list[Banner], now: datetime,
           next_starts: "dict[str, tuple[datetime | None, str]] | None" = None,
           notes: "dict[str, str] | None" = None,
           trace: "Trace | None" = None,
           failed: "list[str] | None" = None,
           leads: "dict[str, str] | None" = None) -> str:
    """The section at the end of the daily report: a heading that names the time
    zone, then all three games, two lines each, e.g. for Wuthering Waves:

· 当期：但愿长圆如此夜 · 心 · 北京 10-22 09:59 结束 · 剩 21 天 10 小时
        · 下期：余心所向九死未悔 · 锁暝 · 北京 10-22 10:00 开 · 11-11 11:59 结束
    """
    if trace is not None:
        trace.nexts = dict(next_starts or {})
        trace.notes = dict(notes or {})
    live: dict[str, list[Banner]] = {}
    for b in sorted((x for x in banners if running(x, now)), key=lambda x: x.end or datetime.max):
        live.setdefault(b.game, []).append(b)
    nxt = {g: v for g, v in (next_starts or {}).items()
           if v[1] and (v[0] is None or v[0] > now
                        # a date-only start stays until that day is over
                        or ((v[0].hour, v[0].minute) == (0, 0) and v[0].date() == now.date()))}
    nt = notes or {}
    lost: dict[str, list[str]] = {}
    for f in failed or ():
        for g in _GAME_ORDER:
            if f.startswith(g):
                lost.setdefault(g, []).append(f[len(g):].strip().removeprefix("（").removesuffix("）"))
    blocks: list[str] = []
    for game in _GAME_ORDER:
        lines = [game]
        if game in lost:
            # 卡池没读到：原因推企微群（不锁关机），日报里这一块照留，写一行 NOT_READ 加原因。
            from ark_relay.features import errwatch  # noqa: PLC0415
            why = "；".join(dict.fromkeys(w for w in lost[game] if w))
            log.warning("卡池未读到（日报写了没取到）：%s（%s）", game, why or "原因见上一条",
                        extra=errwatch.no_hold())
            blocks.append(f"{game}\n{texts.BANNER_NOT_READ}（{why + '；' if why else ''}原因已推群）")
            continue
        when, who = nxt.get(game, (None, ""))
        swapped = False
        for b in live.get(game, []):
            if b.end is None:
                # 官方公告写「版本更新维护前」且尚未公布维护时刻：如实展示官方预告（不含报错词）
                lines.append(f"· 当期：{b.name} · {'、'.join(b.chars)} · 版本更新维护前结束（几点官方还没公布）")
                continue
            swap = when is not None and abs(when - b.end) <= _SWAP
            swapped |= swap
            lines.append(f"· 当期：{b.name} · {'、'.join(b.chars)} · 北京 {_stamp(b.end)} "
                         f"{'换池' if swap else '结束'} · 剩 {(b.end - now).days} 天 "
                         f"{(b.end - now).seconds // 3600} 小时")
        if game not in live:
            lines.append("· 当期无新角色卡池")
        if who:
            ln = _next_line(when, who, swapped, nt.get(game, ""),
                            trace.until.get(game) if trace is not None else None,
                            trace.how.get(game, "") if trace is not None else "")
        elif game in (leads or {}):
            ln = f"· 下期：{leads[game]}"
        else:
            ln = "· 下期：官方未公告" + (f" · {nt[game]}" if game in nt else "")
        if trace is not None and (why := gate_preview(ln, trace)):
            from ark_relay.features import errwatch  # noqa: PLC0415
            # 来源核对不通过直接推企微群并扣下该行，绝不把「⚠️ 没通过来源核对」塞进日报。
            log.warning("卡池下期没通过来源核对，扣下：%s ← %s", ln, why, extra=errwatch.no_hold())
            trace.withheld.append(f"{ln} ← {why}")
        else:
            lines.append(ln)
        for st, w2, en in (trace.also.get(game, ()) if trace is not None and who and when else ()):
            same = st == when
            ln2 = _next_line(st, w2, swapped and same, nt.get(game, "") if same else "", en,
                             trace.how.get(game, "") if same else "")
            if why := gate_preview(ln2, trace):
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.warning("卡池下期没通过来源核对，扣下：%s ← %s", ln2, why, extra=errwatch.no_hold())
                trace.withheld.append(f"{ln2} ← {why}")
            else:
                lines.append(ln2)
        blocks.append("\n".join(lines))
    if not blocks:
        return ""
    return "🎴 卡池（时间为北京时间）\n" + "\n".join(blocks)

# 国内一图流官网入口（彻底清零海外代理与 GitHub 镜像死链，纯国内直连）
_AK_YITULIU_HOME = "https://ark.yituliu.cn/"
_EF_YITULIU_PAGE = "https://ef.yituliu.cn/tools/gacha-calculator"
_EF_YITULIU_HOME = "https://ef.yituliu.cn/"
_AK_SCHEDULE = [_AK_YITULIU_HOME]
_EF_YITULIU = [_EF_YITULIU_PAGE, _EF_YITULIU_HOME]

_AK_SCRIPT_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']*?/assets/[^"']+\.js(?:\?[^"']*)?)["']""", re.I)
_EF_NUXT_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']*?/_nuxt/[^"']+\.js(?:\?[^"']*)?)["']""", re.I)
_EF_ROUTE_IMPORT_RE = re.compile(
    r"""gacha-calculator["'][^;]{0,360}?import\(\s*["']([^"']+\.js)["']""", re.S)
_EF_REL_IMPORT_RE = re.compile(
    r"""(?:from\s*|import\(\s*)["'](\./[^"']+\.js)["']""")

# 仅用于非静默对账粗扫（正式提取全部走顶层属性词法器，避免字符串内假键与嵌套对象串扰）
_AK_KEY_NAME = re.compile(r"""(?<![A-Za-z0-9_$-])(?:"name"|'name'|name)\s*:\s*["']([^"']+)["']""")
_AK_KEY_START = re.compile(r"""(?<![A-Za-z0-9_$-])(?:"startDate"|'startDate'|startDate)\s*:\s*["'](\d{4}-\d{2}-\d{2})["']""")

_EF_KEY_CHAR = re.compile(r"""(?<![A-Za-z0-9_$-])(?:"character"|'character'|character)\s*:\s*["']([^"']+)["']""")
_EF_KEY_POOL = re.compile(r"""(?<![A-Za-z0-9_$-])(?:"poolName"|'poolName'|poolName)\s*:\s*["']([^"']+)["']""")
_EF_KEY_START = re.compile(r"""(?<![A-Za-z0-9_$-])(?:"poolStart"|'poolStart'|poolStart)\s*:\s*["'](\d{4}[/-]\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2}:\d{2})["']""")
_EF_KEY_END = re.compile(r"""(?<![A-Za-z0-9_$-])(?:"poolEnd"|'poolEnd'|poolEnd)\s*:\s*["'](\d{4}[/-]\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2}:\d{2})["']""")

_YITULIU_ALLOWED_DOMAIN = "yituliu.cn"
_FLAT_OBJ_RE = re.compile(r"\{([^{}]*)\}")
_AK_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EF_CLOCK_RE = re.compile(r"^\d{4}[/-]\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2}:\d{2}$")
_JS_SIMPLE_ESCAPES = {
    "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
    "v": "\v", "0": "\0", "\\": "\\", "'": "'", '"': '"', "`": "`", "/": "/",
}
_JS_ESC_RE = re.compile(r"\\(?:u\{([0-9A-Fa-f]+)\}|u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2})|\r\n|\n|\r|(.))", re.S)
_JS_LANG_LOCK = threading.Lock()
_JS_LANG: list = []
_JS_PARSER_LOCAL = threading.local()

def _json(url: str, ua: str, data: "bytes | None" = None,
          headers: "dict | None" = None, timeout: int = 20) -> dict:
    h = {"User-Agent": ua}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    return json.loads(_read(req, url, data, timeout))


def _text(url: str, ua: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    return _read(req, url, None, timeout).decode("utf-8", "replace")


# The pause before the one retry of a read cut short by the network.
_RETRY_PAUSE = 2.0


def _transient(exc: BaseException) -> bool:
    """A read the network cut short (a timeout, a body ended early, a reset, a DNS
    failure, or a gateway's 502 / 503 / 504: netretry.transient) - worth one more try.
    Any other HTTP status is the site's answer and is never retried. 2026-11-07: one
    IncompleteRead from Kuro's getEntryDetail left the running 鸣潮 banner nameless,
    and it was dropped from the report."""
    return netretry.transient(exc)


def _read(req, url: str, data: "bytes | None", timeout: int) -> bytes:
    """The whole answer to `req`, recorded on the day's tape (selfcheck/tape.py).
    A read the network cut short is tried again after _RETRY_PAUSE (rotating to
    another resolved CDN edge IP when available); the last failure is raised."""
    tried_ips: set[str] = set()
    pin_ip = ""
    attempt = 0
    while True:
        peer_box = [""]
        try:
            return _read_once(req, url, data, timeout, pin_ip=pin_ip, peer_box=peer_box)
        except Exception as exc:
            if not _transient(exc):
                raise
            alt = netretry.next_cdn_ip(url, tried_ips, peer_box[0], pin_ip,
                                       opener=urllib.request.urlopen)
            cap = 3 if alt else 2
            if attempt + 1 >= cap:
                raise
            pin_ip = alt
            note = f"（换地址 {alt}）" if alt else ""
            log.info("%s 第一次没读完（%s: %s），%.0f 秒后再读一次%s",
                     url, type(exc).__name__, exc, _RETRY_PAUSE, note)
        _pause(_RETRY_PAUSE)
        attempt += 1


def _read_once(req, url: str, data: "bytes | None", timeout: int, *,
               pin_ip: str = "", peer_box: "list[str] | None" = None) -> bytes:
    # 国产游戏卡池与一图流统一经国内白名单与逐跳防跳转护栏（基于 httpx），首跳与 3xx 均拦截
    try:
        with open_domestic_url(
            req, timeout=timeout, pin_ip=pin_ip, opener=urllib.request.urlopen,
        ) as r:
            if peer_box is not None:
                peer_box[0] = netretry.response_peer_ip(r)
            raw = r.read()
    except Exception as exc:
        tape.answer("web", url, req=data, error=exc)
        raise
    tape.answer("web", url, req=data, body=raw, resp=r)
    return raw


def _first(urls: list[str], ua: str, timeout: int = 12) -> str:
    """按顺序尝试拉取候选地址，返回第一个成功的文本，全部失败则抛出最后一次异常。"""
    err: Exception = RuntimeError("no mirror answered")
    for u in urls:
        try:
            return _text(u, ua, timeout)
        except Exception as e:  # noqa: BLE001
            log.debug("候选地址取不到 %s：%s", u, e)
            err = e
    raise err


def _is_allowed_yituliu_url(url: str, base: str) -> bool:
    """一图流静态资源域名白名单：须同时通过国内白名单且属于同源或 *.yituliu.cn，严拒外部 CDN 与海外域名。"""
    if not is_allowed_domestic_url(url):
        return False
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host == _YITULIU_ALLOWED_DOMAIN or host.endswith("." + _YITULIU_ALLOWED_DOMAIN):
        return True
    base_host = (urllib.parse.urlsplit(str(base or "")).hostname or "").lower().rstrip(".")
    return bool(base_host) and host == base_host


def _js_parser():
    """懒加载线程私有 tree-sitter-javascript 纯 C 解析器（共享只读 Language，避免多线程竞态）。"""
    parser = getattr(_JS_PARSER_LOCAL, "parser", None)
    if parser is None:
        import tree_sitter  # noqa: PLC0415
        import tree_sitter_javascript as tsjs  # noqa: PLC0415

        with _JS_LANG_LOCK:
            if not _JS_LANG:
                _JS_LANG.append(tree_sitter.Language(tsjs.language()))
            lang = _JS_LANG[0]
        parser = tree_sitter.Parser(lang)
        _JS_PARSER_LOCAL.parser = parser
    return parser


def _decode_js_escapes(raw: str) -> str:
    """解码 JS 字符串/静态模板串/标识符中的转义序列（支持 \\uHHHH、UTF-16 代理对、\\u{H...}、\\xHH 与续行符）。"""
    if "\\" not in raw:
        return raw

    def _rep(m: re.Match) -> str:
        u_brace, u4, x2, other = m.groups()
        if u_brace is not None:
            cp = int(u_brace, 16)
            return chr(cp) if cp <= 0x10FFFF else m.group(0)
        if u4 is not None:
            return chr(int(u4, 16))
        if x2 is not None:
            return chr(int(x2, 16))
        if other is None:
            return ""  # 反斜杠续行符 \\\n / \\\r\n
        return _JS_SIMPLE_ESCAPES.get(other, other)

    out = _JS_ESC_RE.sub(_rep, raw)
    # 合并 UTF-16 代理对（如 \ud83d\ude00 -> 😀），孤立代理码安全替换为 U+FFFD，确保 UTF-8 编码永不抛错
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in out):
        out = out.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return out


def _decode_js_string_node(node) -> "str | None":
    """从 tree-sitter AST 的 string 或纯静态 template_string 节点提取字符串；含插值 ${...} 返回 None。"""
    if node is None:
        return None
    if node.type == "string":
        raw = node.text.decode("utf-8", "replace")
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            return _decode_js_escapes(raw[1:-1])
        return None
    if node.type == "template_string":
        if any(ch.type == "template_substitution" for ch in node.children):
            return None
        raw = node.text.decode("utf-8", "replace")
        if len(raw) >= 2 and raw[0] == "`" and raw[-1] == "`":
            return _decode_js_escapes(raw[1:-1])
    return None


def _decode_js_key_node(node) -> "str | None":
    """从 tree-sitter pair 的 key 节点提取属性名（兼容标识符、\\u 转义键名与单/双引号键名）。"""
    if node is None:
        return None
    if node.type in ("property_identifier", "private_property_identifier"):
        raw = node.text.decode("utf-8", "replace")
        return _decode_js_escapes(raw) if "\\" in raw else raw
    if node.type == "string":
        return _decode_js_string_node(node)
    return None


def _eval_js_bool_node(node) -> "bool | None":
    """静态求值 JS 布尔字面量与压缩写法（true / false / !0 / !1 / !/*c*/0 / !!0 / !!1）。"""
    neg = False
    saw_bang = False
    cur = node
    while cur is not None:
        t = cur.type
        if t == "parenthesized_expression":
            cur = next((c for c in cur.children if c.is_named and c.type != "comment"), None)
            continue
        if t == "true":
            return (not True) if neg else True
        if t == "false":
            return (not False) if neg else False
        if t == "unary_expression":
            op = cur.child_by_field_name("operator")
            arg = cur.child_by_field_name("argument")
            if op is not None and op.text == b"!" and arg is not None:
                saw_bang = True
                neg = not neg
                cur = arg
                continue
            return None
        if t == "number" and saw_bang:
            num = cur.text.decode("utf-8", "replace").strip()
            if num == "0":
                return (not False) if neg else False
            if num == "1":
                return (not True) if neg else True
            return None
        return None
    return None


def _extract_js_object_fields(obj_node) -> "dict[str, str | bool]":
    """仅读取 tree-sitter `object` 节点直属的 `pair` 标量键值，绝不扫进字符串或嵌套对象内部。"""
    fields: dict[str, str | bool] = {}
    for ch in obj_node.children:
        if ch.type != "pair":
            continue
        key = _decode_js_key_node(ch.child_by_field_name("key"))
        if key is None:
            continue
        val_node = ch.child_by_field_name("value")
        val: str | bool | None = _decode_js_string_node(val_node)
        if val is None:
            val = _eval_js_bool_node(val_node)
        if val is not None:
            fields[key] = val
    return fields


def _extract_js_schedule_items(js: str, matcher) -> list:
    """用 tree-sitter-javascript 真实 JS 语法树迭代后序提取排期对象。

    - 天然免疫箭头函数正则（`e=>/^https?:\\/\\//`）、条件后正则（`if(a)/'/.test(b)`）、
      任意嵌套模板串、注释与字符串内假键；
    - 迭代栈遍历，10 万层深嵌套也不会触发递归栈溢出；
    - 区分「外层容器含排期数组」（如 `{name:"4.0版本", startDate:..., pools:[{甲},{乙}]}`，
      自动解包保留数组里的叶子排期）与「排期自带嵌套子对象」（如 `{name:"真子", sub:{name:"内子"}}`，
      保留外层主排期、忽略子对象）。
    """
    tree = _js_parser().parse((js or "").encode("utf-8", "replace"))
    root = tree.root_node
    stack: list[tuple[object, bool]] = [(root, False)]
    # node.id -> (经由 array 后代收到的排期列表, 仅经由非 array 后代收到的排期列表)
    results: dict[int, tuple[list, list]] = {}
    while stack:
        node, visited = stack.pop()
        if not visited:
            stack.append((node, True))
            for ch in reversed(node.children):
                if ch.child_count > 0 or ch.type == "object":
                    stack.append((ch, False))
            continue
        arr_items: list = []
        dir_items: list = []
        for ch in node.children:
            got = results.pop(ch.id, None)
            if got is not None:
                arr_items.extend(got[0])
                dir_items.extend(got[1])
        ntype = node.type
        if ntype == "array":
            if arr_items or dir_items:
                results[node.id] = (arr_items + dir_items, [])
        elif ntype == "object":
            own = matcher(_extract_js_object_fields(node))
            if own is None:
                if arr_items or dir_items:
                    results[node.id] = (arr_items, dir_items)
            elif arr_items:
                # 外层对象虽自带同名字段，但内部数组装着子排期条目：视为容器，输出数组内的叶子排期
                results[node.id] = (arr_items, [])
            else:
                # 叶子排期条目：丢弃直属非数组嵌套子对象（如 sub:{...}）
                results[node.id] = ([], [own])
        elif arr_items or dir_items:
            results[node.id] = (arr_items, dir_items)
    root_got = results.pop(root.id, ([], []))
    return root_got[0] + root_got[1]


def extract_ak_schedule_urls(page_html: str, base: str = _AK_YITULIU_HOME) -> list[str]:
    """从方舟一图流首页 HTML 动态提取入口 JS chunk（例如 /assets/main-<hash>.js）。

    仅接受同源或 *.yituliu.cn 的静态脚本，严拒外部 CDN / 海外域名外链；
    优先排列含 main 的入口包，避免硬编码构建 hash，官网发版后自动跟进。
    """
    seen: set[str] = set()
    mains: list[str] = []
    others: list[str] = []
    for m in _AK_SCRIPT_RE.finditer(page_html or ""):
        u = urllib.parse.urljoin(base, m.group(1))
        if not _is_allowed_yituliu_url(u, base) or u in seen:
            continue
        seen.add(u)
        if "/main-" in u or "/index-" in u:
            mains.append(u)
        else:
            others.append(u)
    return mains + others


def _parse_ak_date(raw_date: str) -> "datetime | None":
    if not _AK_DATE_RE.match(raw_date):
        return None
    try:
        return datetime.strptime(raw_date, "%Y-%m-%d")
    except ValueError:
        return None


def _match_ak_schedule_fields(fields: "dict[str, str | bool]") -> "tuple[str, datetime, bool, bool] | None":
    """把单个 JS 对象顶层标量字段校验并转为方舟排期条目 (卡池名, 开始日期, 已官宣, 已下架)。"""
    name_val = fields.get("name")
    start_val = fields.get("startDate")
    if not isinstance(name_val, str) or not name_val or not isinstance(start_val, str):
        return None
    dt = _parse_ak_date(start_val)
    if dt is None:
        return None
    # 一图流 gachaScheduleOptions 原始键名（判断排期条目是否已下架，非脚本开关）
    is_off = "disabled" in fields and fields["disabled"] is True
    announced = fields.get("accuracyFlag") is not False
    return name_val, dt, announced, is_off


def parse_ak_schedule(js: str) -> "list[tuple[str, datetime, bool]]":
    r"""解析方舟一图流 gachaScheduleOptions -> [(卡池名, 开始日期, 是否已官宣)]（按日期升序）。

    基于 tree-sitter-javascript 纯 C 静态语法树：
    - 兼容 true/false/!0/!1/!!0、单/双引号/静态模板串、有无引号与 \u 转义键名；
    - 免疫箭头函数正则（`e=>/^https?:\/\//`）、条件后正则、嵌套模板串、字符串内假键与嵌套子对象；
    - 自动区分外层容器与叶子排期数组，并按最终结果条数与原文粗扫对账，异常丢失立刻打纯中文 WARNING。
    """
    raw = js or ""
    if "startDate" not in raw and "\\u" not in raw:
        return []

    items = _extract_js_schedule_items(raw, _match_ak_schedule_fields)
    out: "list[tuple[str, datetime, bool]]" = []
    seen_all: set[tuple[str, datetime]] = set()
    disabled_count = 0
    for name_val, dt, announced, disabled in items:
        key = (name_val, dt)
        if key in seen_all:
            continue
        seen_all.add(key)
        if disabled:
            disabled_count += 1
            continue
        out.append((name_val, dt, announced))

    final_total = len(out) + disabled_count
    rough = sum(
        1 for m in _FLAT_OBJ_RE.finditer(raw)
        if _AK_KEY_NAME.search(m.group(1)) and _AK_KEY_START.search(m.group(1))
    )
    if final_total < rough or (final_total == 0 and _AK_KEY_NAME.search(raw) and _AK_KEY_START.search(raw)):
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning(
            "方舟一图流排期解析结果少于原文条目数（解析 %d 条，原文检测到 %d 条），已记入告警待这边核对页面格式",
            final_total, max(rough, 1), extra=errwatch.no_hold(),
        )

    out.sort(key=lambda x: x[1])
    return out


def _fetch_ak_schedule(get=None) -> "tuple[str, list[tuple[str, datetime, bool]]]":
    """直连国内方舟一图流官网 https://ark.yituliu.cn/ 动态抓取入口 JS 并解析排期。"""
    fetch = get or (lambda u: _text(u, _UA_BROWSER, timeout=15))
    page = fetch(_AK_YITULIU_HOME)
    direct = parse_ak_schedule(page)
    if direct:
        return _AK_YITULIU_HOME, direct
    chunks = extract_ak_schedule_urls(page, _AK_YITULIU_HOME)
    last_err: Exception | None = None
    for chunk_url in chunks[:8]:
        try:
            js = fetch(chunk_url)
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        rows = parse_ak_schedule(js)
        if rows:
            return chunk_url, rows
    if last_err is not None:
        raise last_err
    raise ValueError(f"方舟一图流官网未解析出排期数据（已检查 {len(chunks[:8])} 个页面脚本）")


def _parse_ef_clock(text: str) -> datetime:
    s = str(text or "").strip().replace("-", "/")
    return datetime.strptime(s, "%Y/%m/%d %H:%M:%S")


def _parse_ef_clock_safe(raw_clock: str) -> "datetime | None":
    if not _EF_CLOCK_RE.match(raw_clock):
        return None
    try:
        return _parse_ef_clock(raw_clock)
    except ValueError:
        return None


def _match_ef_schedule_fields(fields: "dict[str, str | bool]") -> "tuple[str, str, datetime, datetime] | None":
    """把单个 JS 对象顶层标量字段校验并转为终末地排期条目 (干员名, 卡池名, 开始时刻, 结束时刻)。"""
    ch, pl = fields.get("character"), fields.get("poolName")
    st_s, en_s = fields.get("poolStart"), fields.get("poolEnd")
    if not (isinstance(ch, str) and ch and isinstance(pl, str) and pl
            and isinstance(st_s, str) and isinstance(en_s, str)):
        return None
    st_dt, en_dt = _parse_ef_clock_safe(st_s), _parse_ef_clock_safe(en_s)
    if st_dt is None or en_dt is None:
        return None
    return ch, pl, st_dt, en_dt


def parse_ef_yituliu(rows) -> "list[tuple[str, str, datetime, datetime]]":
    """解析终末地一图流 pool_info_table -> [(干员名, 卡池名, 开始时刻, 结束时刻)]。

    兼容两类输入：
    1. 已解析的 list[dict]（保留既有单测与结构化调用兼容）；
    2. 字符串形式的 JSON 数组或 Nuxt/Vite 压缩 JS chunk（走 tree-sitter-javascript 语法树并按最终条数对账）。
    """
    out: "list[tuple[str, str, datetime, datetime]]" = []
    seen: set[tuple[str, str, datetime, datetime]] = set()
    if isinstance(rows, str):
        raw = rows.strip()
        if raw.startswith("["):
            try:
                rows = json.loads(raw)
            except ValueError:
                pass
    if isinstance(rows, str):
        if "poolStart" not in rows and "\\u" not in rows:
            return []
        for item in _extract_js_schedule_items(rows, _match_ef_schedule_fields):
            if item not in seen:
                seen.add(item)
                out.append(item)

        final_total = len(out)
        rough = sum(
            1 for m in _FLAT_OBJ_RE.finditer(rows)
            if (_EF_KEY_CHAR.search(m.group(1)) and _EF_KEY_POOL.search(m.group(1))
                and _EF_KEY_START.search(m.group(1)) and _EF_KEY_END.search(m.group(1)))
        )
        if final_total < rough or (
            final_total == 0
            and _EF_KEY_CHAR.search(rows) and _EF_KEY_POOL.search(rows)
            and _EF_KEY_START.search(rows) and _EF_KEY_END.search(rows)
        ):
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning(
                "终末地一图流排期解析结果少于原文条目数（解析 %d 条，原文检测到 %d 条），已记入告警待这边核对页面格式",
                final_total, max(rough, 1), extra=errwatch.no_hold(),
            )

        return sorted(out, key=lambda x: x[2])
    for r in rows or []:
        try:
            item = (str(r["character"]), str(r["poolName"]),
                    _parse_ef_clock(r["poolStart"]), _parse_ef_clock(r["poolEnd"]))
        except (KeyError, TypeError, ValueError):
            continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    return sorted(out, key=lambda x: x[2])


def extract_ef_nuxt_chunks(page_html: str, base: str = _EF_YITULIU_PAGE) -> list[str]:
    """从终末地一图流页面 HTML 提取 Nuxt 入口 JS chunk 列表（仅限同源或 *.yituliu.cn）。"""
    out: list[str] = []
    seen: set[str] = set()
    for m in _EF_NUXT_RE.finditer(page_html or ""):
        u = urllib.parse.urljoin(base, m.group(1))
        if not _is_allowed_yituliu_url(u, base) or u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def extract_ef_gacha_chunks(js_text: str, js_url: str) -> list[str]:
    """从 Nuxt 入口 JS 或抽卡计算器路由 chunk 提取下游数据 chunk 地址（仅限同源或 *.yituliu.cn）。"""
    out: list[str] = []
    seen: set[str] = set()
    # 优先匹配 /tools/gacha-calculator 路由指向的页面组件 chunk
    for m in _EF_ROUTE_IMPORT_RE.finditer(js_text or ""):
        u = urllib.parse.urljoin(js_url, m.group(1))
        if not _is_allowed_yituliu_url(u, js_url) or u in seen:
            continue
        seen.add(u)
        out.append(u)
    # 若本身就是路由组件 chunk（没有路由表），顺着同目录静态/动态 ./xxx.js 依赖找数据表
    if not out:
        for m in _EF_REL_IMPORT_RE.finditer(js_text or ""):
            u = urllib.parse.urljoin(js_url, m.group(1))
            if not _is_allowed_yituliu_url(u, js_url) or u in seen:
                continue
            seen.add(u)
            out.append(u)
    return out


def _fetch_ef_yituliu(get=None) -> "tuple[str, list[tuple[str, str, datetime, datetime]]]":
    """直连国内终末地一图流官网 https://ef.yituliu.cn/ 动态解析 Nuxt chunk 里的 pool_info_table。"""
    fetch = get or (lambda u: _text(u, _UA_BROWSER, timeout=15))
    page_url, page = "", ""
    last_err: Exception | None = None
    for candidate in _EF_YITULIU:
        try:
            page = fetch(candidate)
            page_url = candidate
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
    if not page_url:
        raise last_err or RuntimeError("终末地一图流官网打不开")

    direct = parse_ef_yituliu(page)
    if direct:
        return page_url, direct

    # 按入口 HTML -> Nuxt 入口 chunk -> gacha-calculator 路由 chunk -> 数据 chunk（最多 2 跳、12 个包）查找
    queue: list[tuple[str, int]] = [(u, 0) for u in extract_ef_nuxt_chunks(page, page_url)]
    visited: set[str] = set()
    budget = 12
    while queue and budget > 0:
        chunk_url, depth = queue.pop(0)
        if chunk_url in visited:
            continue
        visited.add(chunk_url)
        budget -= 1
        try:
            js = fetch(chunk_url)
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        rows = parse_ef_yituliu(js)
        if rows:
            return chunk_url, rows
        if depth < 2:
            for nxt in extract_ef_gacha_chunks(js, chunk_url):
                if nxt not in visited:
                    queue.append((nxt, depth + 1))
    if last_err is not None and not visited:
        raise last_err
    raise ValueError(f"终末地一图流官网未解析出排期数据（已检查 {len(visited)} 个页面脚本）")


def _yituliu_future(game: str, now: datetime, tr: "Trace") -> "list[tuple[str, datetime, bool]]":
    """直连国内一图流官网读取未来排期并记入 trace（仅作辅助参考，取不到不影响日报主流程）。"""
    try:
        if game == "明日方舟":
            src_url, rows = _fetch_ak_schedule()
            fut = [x for x in rows if x[1] > now]
        else:
            src_url, rows = _fetch_ef_yituliu()
            fut = [(f"{c}「{p}」", st, False) for c, p, st, _en in rows if st > now]
    except Exception:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("%s一图流取不到", game, exc_info=True, extra=errwatch.no_hold())
        return []
    tr.src(game, "一图流", src_url, "今后条目：" + ("、".join(
        f"{n} {st:%Y-%m-%d}（{'已官宣' if ok else '一图流预测，不写'}）" for n, st, ok in fut) or "无"))
    return fut
_AK_NEWS_ITEM = re.compile(r'\\"cid\\":\\"(\d+)\\",\\"tab\\":\\"\w+\\",\\"sticky\\":(?:true|false),\\"title\\":\\"([^"\\]+)\\",\\"author\\":\\"[^"\\]*\\",\\"displayTime\\":(\d+)')


def _html_plain_text(html_body: str, *, sep: str = " ") -> str:
    """用 selectolax (Lexbor HTML5) 解析 HTML 正文为纯文本并自动还原实体。"""
    from selectolax.lexbor import LexborHTMLParser  # noqa: PLC0415

    text = LexborHTMLParser(html_body or "").text(separator=sep)
    if sep == "":
        return text.replace("\xa0", "")
    return re.sub(r"\s+", " ", text)


_AK_ESC_RE = re.compile(r'\\(?:u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2})|(["\\/bfnrt]))')
_AK_SIMPLE_ESC = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _ak_article_text(raw: str) -> str:
    """Official-site articles are Next.js rendered: decode JSON/Unicode escapes directly
    on Unicode text (preserving literal backslashes such as 「干员A \\ 干员B」 and real
    \\uXXXX CJK escapes without latin-1 round-tripping).
    """
    def _rep(m: re.Match) -> str:
        u4, x2, ch = m.groups()
        if u4 is not None:
            return chr(int(u4, 16))
        if x2 is not None:
            return chr(int(x2, 16))
        return _AK_SIMPLE_ESC[ch]

    body = _AK_ESC_RE.sub(_rep, raw or "")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in body):
        body = body.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return _html_plain_text(body)


def crosscheck(game: str, a_name: str, a: Banner, b_name: str, b: "Banner | None") -> str:
    """One line for the section's 核对 footer: the two sources agree, or how they differ.

    `b` is what the second source says about the banner `a` (None: it has no such
    banner). Compared: banner name, the characters (b's must be within a's), start
    and end; a start or end that `b` does not print (None) is skipped and the line
    says so, never filled from `a` (that compared a source with itself). A one-hour skew is tolerated only when one side gives a date without a
    clock (00:00).
    """
    if b is None:
        return f"{game}：{a_name} 有「{a.name}」，{b_name} 里找不到 ✗"
    diffs = [text for _kind, text in _xdiffs(a_name, a, b_name, b)]
    if diffs:
        return f"{game}：{a_name} 和 {b_name} 对不上 ✗（" + "；".join(diffs) + "）"
    if b.start is None and b.end is None:
        return f"{game}：{b_name}没写开始和结束时刻，只核了池名和角色 ✓"
    if b.start is None:
        return f"{game}：{a_name}={b_name} ✓（{b_name}开始写「{b.start_note}」，只核了结束）"
    if b.end is None:
        return f"{game}：{a_name}={b_name} ✓（{b_name}没写结束时刻，只核了开始）"
    return f"{game}：{a_name}={b_name} ✓"


def same_clock(x: datetime, y: datetime) -> bool:
    """Two printed times of one banner agree: to the minute (Skland ends at 11:59:59,
    the bulletin writes 11:59), or by date alone when either side gives a date with
    no clock (00:00)."""
    if (x.hour, x.minute) == (0, 0) or (y.hour, y.minute) == (0, 0):
        return x.date() == y.date()
    return x.replace(second=0, microsecond=0) == y.replace(second=0, microsecond=0)


NAME_CUT_MIN = 4


def name_cut_short(wiki: str, official: str) -> bool:
    """The wiki printed only the beginning of the official banner name."""
    bare = lambda n: re.sub(r"^【[^】]*】", "", n)  # noqa: E731
    w, o = bare(wiki), bare(official)
    return len(w) >= NAME_CUT_MIN and len(o) > len(w) and o.startswith(w)


def _xdiffs(a_name: str, a: Banner, b_name: str, b: Banner) -> "list[tuple[str, str]]":
    """crosscheck's differences as (kind, text): kind is 池名, 角色, 开始 or 结束."""
    diffs = []
    # PRTS prefixes some names with the banner kind (【限定寻访·夏季】海渊巡游)
    bare = lambda n: re.sub(r"^【[^】]*】", "", n)  # noqa: E731
    if a.name and b.name and bare(a.name) != bare(b.name):
        diffs.append(("池名", f"池名 {a_name}「{a.name}」/ {b_name}「{b.name}」"))
    if b.chars and not set(b.chars) <= set(a.chars):
        diffs.append(("角色", f"角色 {a_name} {'、'.join(a.chars)} / {b_name} {'、'.join(b.chars)}"))
    for label, x, y in (("开始", a.start, b.start), ("结束", a.end, b.end)):
        if y is None:
            # 「3.7版本更新后」 or a bulletin that prints no closing clock: nothing
            # to compare on that side, the footer says which one was skipped
            continue
        if not same_clock(x, y):
            diffs.append((label, f"{label} {a_name} {x:%m-%d %H:%M} / {b_name} {y:%m-%d %H:%M}"))
    return diffs


def crosscheck_fix(game: str, a_name: str, a: Banner, b_name: str, b: "Banner | None",
                   now: datetime, tr: "Trace | None" = None) -> "tuple[Banner, str]":
    """crosscheck, and the differences that are corrected rather than flagged: the
    wiki `a` (Skland / PRTS / Kuro BBS) and the first-party `b` agree on the name and
    the characters and differ only in the opening and/or the end that `b` prints.
    `a` then takes `b`'s times and the line is a ✓ that names both values; #66 counts
    it with what the official sources filled in, and a corrected end goes into
    `tr.ends` (the report prints it). A wiki name that is only the beginning of the
    official one (name_cut_short) is corrected the same way: `a` takes `b`'s name.
    Anything else is crosscheck's line unchanged: any other name difference or a
    character difference stays a ✗, and so does an official opening still
    to come or an official close already past (the wiki says open, the official
    source says not yet / no longer: correcting it would take a banner off the report
    on one source's word).
    """
    if b is None:
        return a, crosscheck(game, a_name, a, b_name, b)
    diffs = dict(_xdiffs(a_name, a, b_name, b))
    cut = "池名" in diffs and name_cut_short(a.name, b.name)
    if (not diffs or not set(diffs) <= ({"开始", "结束", "池名"} if cut else {"开始", "结束"})
            or ("开始" in diffs and b.start > now) or ("结束" in diffs and b.end < now)):
        return a, crosscheck(game, a_name, a, b_name, b)
    fixed = replace(a, name=b.name if cut else a.name,
                    start=b.start if "开始" in diffs else a.start,
                    end=b.end if "结束" in diffs else a.end)
    if "结束" in diffs and tr is not None:
        tr.ends |= _stamps(b.end)
    said = ("、".join(diffs) + "都不同（" + "；".join(diffs.values()) + "）" if len(diffs) > 1
            else next(iter(diffs)) + "不同（" + next(iter(diffs.values())).split(" ", 1)[1] + "）")
    tail = ("" if b.start is not None and b.end is not None
            else f"（{b_name}没写结束时刻，只核了开始）" if b.end is None
            else f"（{b_name}开始写「{b.start_note}」，只核了结束）")
    return fixed, f"{game}：{a_name} 和 {b_name} {said}，已按{b_name}补正 ✓{tail}"


def official_fill(game: str, main: str, b: Banner, by: str, tr: "Trace") -> None:
    """主数据源漏掉已开启的官方当期卡池时按官方来源补全；
    无论官方是否已公布结束时刻，均打 WARNING 直推企微群暴露主源漏项（绝不进日报）。
    """
    when = f"{b.start:%m-%d %H:%M}" if b.start else (b.start_note or "开始时刻没写")
    from ark_relay.features import errwatch  # noqa: PLC0415
    if b.end is not None:
        tr.ends |= _stamps(b.end)
        tr.checks.append(f"{game}：{main}里没有在开的「{b.name}」，{by}写着 {when} 开、"
                         f"{b.end:%m-%d %H:%M} 结束，已按官方补进当期 ✓")
        # 主数据源漏掉当期卡池属于真实数据源异常：保持 warning 直推企微群（不锁关机）。
        log.warning("%s：%s里没有正在开的「%s」（%s），已按%s补进当期\n%s 开，%s 结束",
                    game, main, b.name, "、".join(b.chars), by, when, f"{b.end:%Y-%m-%d %H:%M}",
                    extra=errwatch.no_hold())
        return
    tr.checks.append(f"{game}：{main}里没有在开的「{b.name}」，{by}写着 {when} 开，"
                     f"结束时刻官方还没公布，已补进当期但没有倒计时 ✗")
    log.warning("%s：%s里没有正在开的「%s」（%s），%s写着 %s 开，结束时刻哪个官方来源都没给，当期一行没有倒计时",
                game, main, b.name, "、".join(b.chars), by, when, extra=errwatch.no_hold())


def _ef_cms_text(html_body: str) -> str:
    """The CMS API returns the article HTML once-escaped as a JSON string, so Lexbor
    HTML5 text extraction handles both tags and HTML entities cleanly.
    """
    return _html_plain_text(html_body)


def _pause(seconds: float) -> None:
    import time  # noqa: PLC0415
    time.sleep(seconds)


def record_history(state_dir, game: str, periods: "list[dict]") -> "list[str]":
    """Keep the ended periods in `banners/history.json` and say which ones changed.

    An ended period is a fixed fact, so a (version, part) whose recorded (start, end)
    is not in what is read now means one of the two reads is wrong: it is returned as a
    sentence (the caller warns) and the record is replaced, so it is said once."""
    from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
    import time  # noqa: PLC0415
    path = Path(state_dir) / "banners" / "history.json"
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        data = {}
    except OSError:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("往期卡池记录 %s 读不出来，跳过写回以免盖掉历史", path, exc_info=True)
        log.warning("往期卡池记录读不出来，跳过写回以免盖掉历史", exc_info=True, extra=errwatch.no_hold())
        return []
    else:
        try:
            loaded = json.loads(raw_text)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            data = loaded
        else:
            from ark_relay.features import errwatch  # noqa: PLC0415
            aside = path.with_name(f"{path.stem}.corrupt-{int(time.time())}{path.suffix}")
            try:
                path.replace(aside)
            except OSError:
                aside = path
            log.debug("往期卡池记录 %s 已损坏，已挪到 %s 并重建", path, aside.name)
            log.warning("往期卡池记录已损坏，已移走原文件并重建", extra=errwatch.no_hold())
            data = {}
    old = data.get(game, {})
    if not isinstance(old, dict):
        old = {}
    new: "dict[str, list]" = {}
    for p in periods:
        new.setdefault(f"{p['ver']}|{p['part']}", []).append(
            [f"{p['start']:%Y-%m-%d %H:%M}", f"{p['end']:%Y-%m-%d %H:%M}"])
    changes = []
    for k, spans in old.items():
        gone = [x for x in spans if k in new and x not in new[k]]
        if gone:
            changes.append(f"{game}往期「{k.replace('|', ' ')}」的起止变了：以前记的 {gone}，这次读到 {new[k]}")
    old.update(new)
    data[game] = old
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))
    return changes


def update_history(state_dir, now: datetime) -> "list[str]":
    """The history step of the daily banner run: one game failing does not stop the
    others, nothing raises, and what changed is returned."""
    out: "list[str]" = []
    for game, step in (("鸣潮", lambda: update_wuwa_history(state_dir, now)),
                       ("终末地", lambda: update_endfield_history(state_dir)),
                       ("明日方舟", lambda: update_arknights_history(state_dir))):
        try:
            out += step()[1]
        except Exception:
            log.info("%s往期卡池更新没做成", game, exc_info=True)
    return out


def collect(now: datetime, *, skland_token: str = "",
            cred=None, sk_get=None, failed: "list[str] | None" = None,
            notes: "dict[str, str] | None" = None, trace: "Trace | None" = None,
            leads: "dict[str, str] | None" = None, read_image=None, state_dir=None
            ) -> "tuple[list[Banner], dict[str, tuple[datetime | None, str]]]":
    """Pull all three games. If one cannot be fetched, that line is missing and the
    others are unaffected.

    `state_dir`, when given, runs the cross-day gate (check_continuity) on what
    was read: a banner an earlier report announced must not turn into 「当期无新角色
    卡池」 once it has opened.

    Only Endfield needs `skland_token` (or the caller supplies `cred`/`sk_get`
    directly, which is how the tests inject it). Arknights uses PRTS and Wuthering
    Waves uses Kuro BBS; neither needs a token.
    The request-signing chain lives in skland.py and is not rebuilt here.

    `notes`, when given, is filled with other published facts for a game whose
    next banner is not announced (Wuthering Waves' teased characters and
    maintenance window) - never a date that was worked out.
    `leads`, when given, is filled with an official hint that stands in for the
    unannounced next banner (Arknights: the newsletter's event with new operators).
    `failed`, when given, is filled with the games whose source could not be read.
    Without it a missing section of the report looked exactly like "no banner
    running" - and he reads this section every day to decide when to save stones.
    """
    failed = failed if failed is not None else []
    if sk_get is None and skland_token:
        try:
            from ark_relay.core import skland  # noqa: PLC0415 - needed only here
            try:
                cred = skland.login(skland_token)
            except Exception as exc:
                if not _transient(exc):
                    raise
                log.info("森空岛登录第一次没读完（%s: %s），%.0f 秒后再试一次",
                         type(exc).__name__, exc, _RETRY_PAUSE)
                _pause(_RETRY_PAUSE)
                cred = skland.login(skland_token)

            def sk_get(path):
                try:
                    return skland.get(cred, path)
                except Exception as exc:
                    if not _transient(exc):
                        raise
                    log.info("森空岛 %s 第一次没读完（%s: %s），%.0f 秒后再读一次",
                             path, type(exc).__name__, exc, _RETRY_PAUSE)
                    _pause(_RETRY_PAUSE)
                    return skland.get(cred, path)
        except Exception:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("森空岛登录失败，终末地卡池这一行不出", exc_info=True, extra=errwatch.no_hold())
            sk_get = None
            failed.append("终末地（森空岛登录失败）")
    elif sk_get is None:
        # No token: Endfield is not read, and must not read as "no banner".
        failed.append("终末地（没有森空岛令牌）")
    rows: list[Banner] = []
    nxt: "dict[str, tuple[datetime | None, str]]" = {}
    try:
        ak, ak_next = _arknights(now, trace, leads, failed)
        rows += ak
        if ak_next:
            nxt["明日方舟"] = ak_next      # _arknights already returns (time, who)
    except Exception:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("方舟卡池整段失败", exc_info=True, extra=errwatch.no_hold())
        failed.append("明日方舟")
    if sk_get is not None:
        try:
            ef, ef_next = _endfield(cred, sk_get, now, trace, notes, failed)
            rows += ef
            if ef_next:
                nxt["终末地"] = ef_next
        except Exception:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("终末地卡池整段失败", exc_info=True, extra=errwatch.no_hold())
            failed.append("终末地")
    try:
        ww, ww_next = _wuwa(now, notes, trace, read_image)
        rows += ww
        if ww_next:
            nxt["鸣潮"] = ww_next
    except Exception:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("鸣潮卡池整段失败", exc_info=True, extra=errwatch.no_hold())
        failed.append("鸣潮")
    if state_dir is not None:
        check_continuity(state_dir, now, rows, failed, trace if trace is not None else Trace.new())
    return rows, nxt


# How far back the cross-day gate looks for an announcement, and how long after its
# opening an announced banner with no published end is still expected to run: every
# new-character banner of the three games has run at least 10 days (PRTS and Kuro
# histories, banners/history.json), so a week is inside any of them.
_GATE_LOOKBACK = timedelta(days=10)
_GATE_SPAN = timedelta(days=7)


_SNAP_ERRS: set[tuple[str, str]] = set()


def _announced(state_dir, now: datetime) -> "dict[str, tuple[datetime, str, datetime | None, str]]":
    """{game: (start, who, end or None, the snapshot it is from)}: the latest banner
    an earlier snapshot (banners/<day>.json, up to _GATE_LOOKBACK back) announced
    as opening at or before `now` and not yet over. A date-only start counts from
    the day after (its clock is not published)."""
    out: "dict[str, tuple[datetime, str, datetime | None, str]]" = {}
    d = Path(state_dir) / "banners"
    day = (now - _GATE_LOOKBACK).date()
    while day <= now.date():
        f = d / f"{day:%Y-%m-%d}.json"
        day += timedelta(days=1)
        try:
            snap = json.loads(f.read_text(encoding="utf-8"))
        except FileNotFoundError:
            _SNAP_ERRS.intersection_update({k for k in _SNAP_ERRS if k[0] != str(f)})
            continue
        except (OSError, ValueError) as e:
            log.debug("读取卡池历史快照 %s 失败：%s: %s", f, type(e).__name__, e)
            err_key = (str(f), type(e).__name__)
            if err_key not in _SNAP_ERRS:
                from ark_relay.features import errwatch  # noqa: PLC0415
                _SNAP_ERRS.add(err_key)
                log.warning("卡池前一天历史记录（%s）读不出来，跨日核对暂跳过这一天", f.stem,
                            extra=errwatch.no_hold())
            continue
        _SNAP_ERRS.intersection_update({k for k in _SNAP_ERRS if k[0] != str(f)})
        until = snap.get("until") or {}
        for game, (w, who) in (snap.get("next") or {}).items():
            try:
                start = datetime.strptime(w, "%Y-%m-%d %H:%M") if w else None
                end = datetime.strptime(until[game], "%Y-%m-%d %H:%M") if until.get(game) else None
            except (TypeError, ValueError):
                continue
            if start is None or not who:
                continue
            opened = (now.date() > start.date() if (start.hour, start.minute) == (0, 0) else start <= now)
            if not opened or (end is not None and end < now) or (end is None and now - start > _GATE_SPAN):
                continue
            if game not in out or start >= out[game][0]:
                out[game] = (start, who, end, f.name)
    return out


def _past_end(state_dir, game: str, who: str, start: datetime) -> "datetime | None":
    """The end banners/history.json holds for `who` opening at `start`, if any."""
    data, _corrupt = read_json_loud(Path(state_dir) / "banners" / "history.json",
                                    what="卡池历史总表", logger=log, expect_type=dict)
    if not isinstance(data, dict):
        return None
    for key, spans in (data.get(game) or {}).items():
        if key.split("|", 1)[-1] != who:
            continue
        for a, b in spans:
            if a == f"{start:%Y-%m-%d %H:%M}":
                return datetime.strptime(b, "%Y-%m-%d %H:%M")
    return None


def check_continuity(state_dir, now: datetime, rows: "list[Banner]", failed: "list[str]",
                     tr: "Trace") -> None:
    """跨日连续性检查：之前预告已开启的卡池若今天全源缺失，有结束时间时按预告补回并打 WARNING 直推企微群；
    无结束时间时记入 failed 并由 #68 报群，日报严格省略该游戏（绝不写「当期无新角色卡池」）。
    """
    tr.continuity = []
    for game, (start, who, end, snap) in sorted(_announced(state_dir, now).items()):
        if any(f.startswith(game) for f in failed):
            continue
        chars, pool = split_who(who)
        names = {c for c in chars.split("、") if c}
        live = [b for b in rows if b.game == game and running(b, now)]
        said = f"{snap} 预告 {start:%m-%d %H:%M} 开 {who}"
        # An announcement that names no banner (「3.8版本第一期」) is met by any
        # running one of that game.
        hit = (any(re.sub(r"^【[^】]*】", "", b.name) == pool or names & set(b.chars) for b in live)
               if pool else bool(live))
        if hit:
            tr.continuity.append([game, "ok", f"{said}，今天当期里有"])
            continue
        end = end or _past_end(state_dir, game, who, start)
        if pool and names and end is not None and end > now:
            rows.append(Banner(game, pool, tuple(sorted(names)), start, end))
            tr.ends |= _stamps(end)
            tr.checks.append(f"{game}：{said}，今天各来源都没读到它，按预告和它公布的 {end:%m-%d %H:%M} 结束补回当期 ✓")
            tr.continuity.append([game, "recovered", f"{said}，今天各来源都没有，按预告补回（{end:%m-%d %H:%M} 结束）"])
            from ark_relay.features import errwatch  # noqa: PLC0415
            # 全部来源均失踪属于真实外部接口故障：保持 warning 直推企微群，不锁关机。
            log.warning("%s：之前预告 %s 开的%s今天哪个来源都没读到，已按预告补回当期\n%s 结束（%s）",
                        game, f"{start:%m-%d %H:%M}", who, f"{end:%Y-%m-%d %H:%M}", snap,
                        extra=errwatch.no_hold())
            continue
        failed.append(f"{game}（{start:%m-%d %H:%M} 已预告开的{who}）")
        tr.continuity.append([game, "lost", f"{said}，今天各来源都没有，按没读到报"])
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("%s：之前预告 %s 开的%s今天哪个来源都没读到，日报已省略该游戏，不写「当期无新角色卡池」",
                    game, f"{start:%m-%d %H:%M}", who, extra=errwatch.no_hold())


def save_trace(state_dir, now: datetime, text: str, tr: "Trace", notifier=None) -> None:
    """Keep the section with its provenance next to the state, one file per day
    (`banners/YYYY-MM-DD.json`), so any line in a report can be traced to the
    URL and field it came from without re-fetching anything.
    """
    try:
        d = Path(state_dir) / "banners"
        d.mkdir(parents=True, exist_ok=True)
        atomic_write_text(d / f"{now:%Y-%m-%d}.json", json.dumps({
            "when": now.strftime("%Y-%m-%d %H:%M:%S"), "text": text, "sources": tr.sources,
            "checks": tr.checks, "withheld": tr.withheld, "problems": tr.problems,
            "starts": sorted(tr.starts), "ends": sorted(tr.ends),
            "next": {g: [w.strftime("%Y-%m-%d %H:%M") if w else None, who]
                     for g, (w, who) in tr.nexts.items()},
            # the next banner's published end: the cross-day gate puts an
            # announced banner back with it when every source has lost it
            "until": {g: f"{w:%Y-%m-%d %H:%M}" for g, w in tr.until.items() if w},
            "opens": tr.opens, "continuity": tr.continuity,
            # what the group's 「明天开新卡池」 adds to `next` (report._announce_banners)
            "notes": dict(tr.notes),
            "also": {g: [[f"{st:%Y-%m-%d %H:%M}", who, f"{en:%Y-%m-%d %H:%M}" if en else None]
                         for st, who, en in rows] for g, rows in tr.also.items()},
        }, ensure_ascii=False, indent=1))
    except OSError:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("卡池来源记录写不进去", exc_info=True, extra=errwatch.no_hold())


def opening_tomorrow(now: datetime,
                     nxt: "dict[str, tuple[datetime | None, str]]"
                     ) -> "list[tuple[str, datetime, str]]":
    """New banners opening tomorrow. Set by the user 2026-08-31: only these get sent
    to the WeChat group.

The comparison is on the **date**, not "within 24 hours" -- the daily report goes
    out in the evening, and at 21:30 "within 24 hours" would sweep in a banner opening
    at six the morning after tomorrow, which is not tomorrow.
    """
    day = (now + timedelta(days=1)).date()
    # No published time (None) means nothing to announce.
    return sorted(((g, w, who) for g, (w, who) in nxt.items()
                   if w is not None and w.date() == day and who), key=lambda x: x[1])


_TEASED = re.compile(r"官方已预告下一版新角色：([^ ·]+)")


def notice_item(game: str, when: datetime, who: str,
                ends: "dict | None" = None, notes: "dict | None" = None) -> dict:
    """One banner of the 「明天开新卡池」 notice, every field it has and what is missing.

    {"game", "pool", "up": [...], "up_from": "卡池公告" | "官方预告" | "", "start",
    "start_has_clock", "end" (None when no source printed it), "missing": [...]}.
    `ends` maps (game, who) to the banner's published end; `notes` is render()'s notes
    (鸣潮's teased characters stand in when the label names none: 「3.8版本第一期」).
    """
    m = _WHO.match(who or "")
    if m:
        chars, pool = m.group(1), m.group(2)
    elif re.search(r"版本|第.期", who or ""):
        chars, pool = "", who or ""      # a version label, not a character
    else:
        chars, pool = who or "", ""
    up = [c for c in re.split(r"[、,，]", chars) if c.strip()]
    up_from = "卡池公告" if up else ""
    if not up and (t := _TEASED.search((notes or {}).get(game, ""))):
        up, up_from = [c for c in t.group(1).split("、") if c], "官方预告"
    end = (ends or {}).get((game, who))
    missing = [x for x, ok in (("卡池名", pool), ("UP 角色", up), ("结束时间", end)) if not ok]
    return {"game": game, "pool": pool, "up": up, "up_from": up_from,
            "start": f"{when:%Y-%m-%d %H:%M}", "start_has_clock": (when.hour, when.minute) != (0, 0),
            "end": f"{end:%Y-%m-%d %H:%M}" if end else None, "missing": missing}


def _fmt_bj_stamp(raw: str | None, has_clock: bool = True) -> str:
    if not raw:
        return ""
    try:
        dt = datetime.strptime(str(raw).strip(), "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return ""
    return f"{dt:%m-%d %H:%M}（北京时间）" if has_clock else f"{dt:%m-%d}"


def format_notice_body(items: list[dict], *, multi_game: bool | None = None) -> str:
    """Format one or more banner items into the unified vertical card body."""
    if not items:
        return ""
    mg = (len({it.get("game") for it in items if it.get("game")}) > 1) if multi_game is None else multi_game
    blocks: list[str] = []
    for it in items:
        lines: list[str] = []
        if mg and it.get("game"):
            lines.append(f"{it['game']}：")
        lines.append(f"卡池：{it['pool']}" if it.get("pool") else "卡池：（卡池名未取到）")
        up = list(it.get("up") or [])
        up_note = "（官方预告）" if it.get("up_from") == "官方预告" and up else ""
        lines.append(f"UP：{'、'.join(up)}{up_note}" if up else "UP：（UP 角色未取到）")
        st = _fmt_bj_stamp(it.get("start"), bool(it.get("start_has_clock", True)))
        lines.append(f"开始：{st}" if st else "开始：（开始时间未取到）")
        en = _fmt_bj_stamp(it.get("end"), True)
        lines.append(f"结束：{en}" if en else "结束：（结束时间未取到）")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def group_notice(due: "list[tuple[str, datetime, str]]",
                 ends: "dict | None" = None,
                 notes: "dict | None" = None) -> "tuple[str, str]":
    """The message sent to the group. Two empty strings when there is nothing.

    Uses the exact same vertical multi-line card format as friend WeChat notices
    (format_notice_body), never dropping missing fields."""
    if not due:
        return "", ""
    items = [notice_item(game, when, who, ends, notes) for game, when, who in due]
    what = "、".join(dict.fromkeys(g for g, _, _ in due))
    return f"🎴 明天开新卡池：{what}", format_notice_body(items)


# The game modules import from this module, so they are loaded after everything above.
# Names that tests and scripts replace on this module (banners.X = fake) are called
# from the game modules as hub.X, so one replacement reaches every caller:
# _ak_prts_rows, _bili_poster, _json, _kuro_poster, _pause, _text,
# _wuwa_calendar_start, collect, endfield_next_from_news, endfield_pool_ends,
# opening_tomorrow, parse_wuwa, parse_wuwa_poster_first_end, save_trace,
# update_arknights_history, update_endfield_history, update_wuwa_history,
# wuwa_calendar_image
from ark_relay.features.arknights import _AK_GAME_LIST, _AK_GAME_POST, _AK_NEWS, _AK_NEWS_API, ak_news_pages, _AK_PAGES, _AK_POST, ak_post_text, _ak_posted, _ak_prts_rows, ak_rarity, AkPast, AkSection, _arknights, arknights_banner_posts, arknights_comm_lead, arknights_game_bulletins, arknights_history, parse_ak_post, parse_arknights, parse_arknights_html, _PRTS, _PRTS_PAGE, _rarity_cache, six_star_only, update_arknights_history  # noqa: E402
from ark_relay.features.endfield import ef_banner_posts, _ef_brief_time, _EF_BRIEFING, ef_briefing_banners, ef_briefing_fetch, ef_briefing_next, _EF_BRIEFING_JS, _EF_BULLETIN, _EF_CMS_LIST, _EF_CMS_POST, ef_cms_posts, _EF_NEWS, ef_next_banner, ef_next_from_rows, ef_official_pools, _EF_SPAN, _endfield, endfield_history, endfield_next_from_briefing, endfield_next_from_news, endfield_pool_ends, endfield_pools_from_notice, parse_endfield, parse_endfield_notice, update_endfield_history  # noqa: E402
from ark_relay.features.wuwa import parse_wuwa, parse_wuwa_calendar, parse_wuwa_notice_banners, parse_wuwa_preview, _wuwa, wuwa_calendar_image, _wuwa_calendar_start, _wuwa_first_half_end, _wuwa_second_half, wuwa_teased, _WW_NOTICE  # noqa: E402
from ark_relay.features.wuwa import _bili_opus_poster, _bili_poster, _bili_space_feed, bili_shape, bili_sign, _BILI_TRIES, bili_wbi_keys, BiliFeedProblem, image_reader, _kuro_poster, KuroListProblem, ocr_strips, parse_wuwa_poster, parse_wuwa_poster_first_end, _site_poster, strip_plan, wuwa_bili_post, wuwa_first_half_notice_end, wuwa_gacha_notice, wuwa_news_post, _wuwa_poster_span, wuwa_site_post  # noqa: E402
from ark_relay.features.wuwa import update_wuwa_history, wuwa_history, wuwa_maint_notice, wuwa_maint_window, wuwa_maintenance, _WW_SITE_ARTICLE, _WW_SITE_ARTICLES  # noqa: E402

__all__ = [
    "AkPast", "AkSection", "Banner", "BiliFeedProblem", "ForbiddenOverseasError", "KuroListProblem", "SERVER_TZ", "Trace",
    "ak_news_pages", "ak_post_text", "ak_rarity", "arknights_banner_posts",
    "arknights_comm_lead", "arknights_game_bulletins", "arknights_history",
    "bili_shape", "bili_sign", "bili_wbi_keys", "check_continuity", "collect", "crosscheck",
    "crosscheck_fix",
    "debut_only", "ef_banner_posts", "ef_briefing_banners", "ef_briefing_fetch", "ef_briefing_next",
    "ef_cms_posts", "ef_next_banner", "ef_next_from_rows", "ef_official_pools",
    "endfield_history", "endfield_next_from_briefing", "endfield_next_from_news",
    "endfield_pool_ends", "endfield_pools_from_notice", "extract_ak_schedule_urls",
    "extract_ef_gacha_chunks", "extract_ef_nuxt_chunks", "format_notice_body", "gate_preview",
    "group_notice", "image_reader", "log", "newest_version", "notice_item", "ocr_strips",
    "official_fill", "opening_tomorrow", "parse_ak_post", "parse_ak_schedule", "parse_arknights",
    "parse_arknights_html", "parse_ef_yituliu", "parse_endfield",
    "parse_endfield_notice", "parse_wuwa", "parse_wuwa_calendar",
    "parse_wuwa_notice_banners", "parse_wuwa_poster", "parse_wuwa_poster_first_end",
    "parse_wuwa_preview", "record_history", "render", "running", "same_clock", "save_trace", "split_who",
    "six_star_only", "strip_plan", "upcoming", "update_arknights_history",
    "update_endfield_history", "update_history", "update_wuwa_history",
    "wuwa_bili_post", "wuwa_calendar_image", "wuwa_first_half_notice_end",
    "wuwa_gacha_notice", "wuwa_history", "wuwa_maint_notice", "wuwa_maint_window",
    "wuwa_maintenance", "wuwa_news_post", "wuwa_site_post", "wuwa_teased",
    # Private names listed because tests and scripts read or replace them as banners.X.
    "_AK_GAME_LIST", "_AK_GAME_POST", "_AK_NEWS", "_AK_NEWS_API", "_AK_PAGES", "_AK_POST", "_BILI_TRIES", "_EF_BRIEFING",
    "_EF_BRIEFING_JS", "_EF_BULLETIN", "_EF_CMS_LIST", "_EF_CMS_POST", "_EF_NEWS",
    "_EF_SPAN", "_PRTS", "_PRTS_PAGE", "_WW_NOTICE", "_WW_SITE_ARTICLE",
    "_WW_SITE_ARTICLES", "_ak_posted", "_ak_prts_rows", "_arknights", "_bili_opus_poster",
    "_bili_poster", "_bili_space_feed", "_ef_brief_time", "_endfield", "_fetch_ak_schedule",
    "_fetch_ef_yituliu", "_kuro_poster", "_rarity_cache", "_site_poster", "_wuwa",
    "_wuwa_calendar_start", "_wuwa_first_half_end", "_wuwa_poster_span",
    "_wuwa_second_half",
]
