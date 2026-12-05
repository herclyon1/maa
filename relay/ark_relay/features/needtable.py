"""Build the need table: what the **newest six-star operator's** full build
(with her signature weapon) needs, per material - already before her banner opens.

## Standards (`games[].standards[]`)

1. `role: "current"` - the newest entry whose 上线时间 is today or earlier (server date):
   the one he raises now. It is `games[].standard` (the default every App falls back
   to), and the game-level `caliber`, `footnote`, `groups`, `useSource`, `originMissing`,
   `rows` and `coverage` mirror it, so an App that knows nothing of the second standard
   shows this one.
2. `role: "next"` - the announced entry with the nearest future 上线时间, kept visible as
   the next one; absent when nothing is announced. When her day comes she becomes the
   current one with no code change. A failure building her does not fail the table:
   it is written to `coverage.nextError` and the table ships with the current one.

Who runs it: the relay, once a server day (needtable.py: rebuilt and put next to the
phone state on COS, where the App reads it), so a new six-star, and her numbers moving
from the wiki cards to the calculator, reach the App without anyone rerunning anything.
By hand, from the Mac (the wrapper reads SKLAND_TOKEN from ~/.config/ark/.env):

python3 scripts/mac/build-need-tables.py                          # live -> web/data/need.json
    python3 scripts/mac/build-need-tables.py --save-fixtures DIR      # live, and keep the (trimmed) responses
    python3 scripts/mac/build-need-tables.py --offline DIR -o FILE    # rebuild from the saved responses
    python3 scripts/mac/build-need-tables.py --rarity 5               # the newest five-star instead
    python3 scripts/mac/build-need-tables.py --char 莱万汀 --weapon 熔铸火焰   # a named pair instead

Endfield only for now. The `games[]` layer is where 明日方舟 / 鸣潮 go later; inside a
game, `standards[]` holds the build standards (above) and `rows` mirrors the first.

## Who (official Skland wiki, `docs/SKLAND-API.md` §8)

1. `GET /web/v1/wiki/item/catalog?typeMainId=1&onlyOnline=true` - subtype 干员 and
   subtype 武器; rarity tag = `brief.subTypeList[subTypeId=10000].value` (`10006`
   six-star, `10005` five-star); `brief.dotType` `label_type_preview` = announced.
2. `GET /web/v1/wiki/item/info?id=<itemId>` - the entry's attributes: operators carry
   `上线时间` and `主要获取方式`, weapons those two and `类型`.
3. Sorted by `上线时间`, future dates included; the current and the next standard are
   picked from that list against the server date (above); `status` says 已实装 or
   未实装 against the same date.
4. Signature weapon = the six-star weapon with her `上线时间`, her `类型` (from
   `search-chars` `weaponType`) and `主要获取方式` 「武库交易所·限时特卖」 (熔铸火焰 for
   莱万汀, 寒夜幽影 for 提弗洛斯; the same-day 苦难的尽头 is battle-pass and is not chosen).
   Not exactly one -> the weapon is 待定 unless `--weapon` names it.

## Where the numbers come from, in order of preference

Level-up gold and exp (1 -> 90) come with any `rules` response; they are read from
hers, else her weapon's, else the first listed weapon's (`coverage.sources.levels`).

## Read-off traps (each pinned by `relay/tests/test_need_table.py`)
"""
from __future__ import annotations

import sys as _sys
import email.message
import gzip
import hashlib
import http.client
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import logging
import threading
from collections import Counter
from datetime import datetime, timedelta
from ark_relay.core.config import SERVER_TZ, atomic_write_text, read_json_loud
from pathlib import Path
from ark_relay.core import notify as netretry
from ark_relay.core import statestore as techlog
from ark_relay.features.phone import cos_put, state_cos, state_key, Mailbox

ZONAI = "https://zonai.skland.com"
# `built`, the same on the Mac and on the machine (time.strftime's %Z is "JST" on one
# and the Windows zone name on the other): server time, a fixed suffix. The App reads
# the date part.
BUILT_FORMAT = "%Y-%m-%d %H:%M UTC+8"
# 第 3 顺位超前预览与物品译名（全切游戏机本机/本地缓存，彻底清零运行期海外 GitHub/jsDelivr 请求）：
# 1 顺位森空岛养成计算器 -> 2 顺位森空岛官网百科卡片 -> 3 顺位本机客户端/本地缓存预览表（缺失时返回空优雅兜底）。
FORESIGHT_LOCAL_FILE = "ForesightCharGrowthTable.json"
FORESIGHT_URL = "local://foresight/ForesightCharGrowthTable.json"
ITEM_NAMES_REL = "locales/interface/zh_cn.json"
ITEM_NAMES_URL = "local://maaend/assets/locales/interface/zh_cn.json"
# MaaEnd 基质数据：一律直读本机已装 MaaEnd 目录（兼容源码 assets/ 子目录与发布版平铺目录，不再静默绕海外拉取）。
ESSENCE_WEAPONS = ("maaend-essence-weapons", "data/EssenceFilter/weapons_output.json")
ESSENCE_POOLS = ("maaend-essence-pools", "data/EssenceFilter/skill_pools.json")
ESSENCE_LOCATIONS = ("maaend-essence-locations", "data/EssenceFilter/locations.json")
ESSENCE_MATCHER = ("maaend-essence-matcher", "data/EssenceFilter/matcher_config.json")
ESSENCE_TARGET = ("maaend-essence-target", "tasks/AutoEssence/Target/Target.json")
ESSENCE_NAMES = ("maaend-essence-names", "locales/interface/zh_cn.json")
# The three essence slots, in the order of a weapon's three skills (MaaEnd slot 1 / 2 / 3;
# its option labels are 「基础属性」 and 「附加 / 技能属性」).
ESSENCE_SLOTS = ("基础属性", "附加属性", "技能属性")
STAR = {"6": "六", "5": "五", "4": "四"}

GAME, GAME_ID = "终末地", "endfield"
SOURCE = ("最新六星与其专武按森空岛百科的「上线时间」「类型」「主要获取方式」定；用量优先森空岛养成计算器 rules，"
          "计算器未收录时读百科词条里的养成材料卡片，两者都没有时读客户端预览表；名字和图标取自 material-list。"
          "方法见 docs/SKLAND-API.md §8")
MAX_SKILL_LEVEL = 12
EXP_CHAR, EXP_WEAPON = "exp:char", "exp:weapon"
RARITY_TAG = {"6": "10006", "5": "10005", "4": "10004"}   # brief.subTypeList[subTypeId=10000].value
SIGNATURE_OBTAIN = "武库交易所·限时特卖"
_DATE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
SRC_CALC = "森空岛养成计算器 rules"
SRC_WIKI = "森空岛百科词条的养成材料卡片（上线前）"
SRC_FORESIGHT = "客户端预览表 ForesightCharGrowthTable（上线前，含天赋树用量）"
# Wiki chapters / widgets that hold the build materials, and the ones deliberately left out.
OP_CHAPTER, OP_WIDGETS = "能力扩延", ("精英化", "战斗技能")
WP_CHAPTER, WP_WIDGETS = "武器总览", ("武器信息",)

# Which sanity stage drops it - MaaEnd's item -> stage mapping (`SupplyPlanMain.json`)
# and `ItemTable.obtainWayIds`, as tabulated in docs/ENDFIELD-SANITY-YIELD.md §A. No
# entry = `stage: null`; unknown is written as unknown.
STAGE = {
    "协议棱柱组": "技能提升 A", "协议棱柱": "技能提升 B",
    "协议圆盘组": "干员进阶 A", "协议圆盘": "干员进阶 B",
    "折金票": "钱币收集",
    "重型强固模具": "武器进阶 A", "强固模具": "武器进阶 B",
    "D96钢样品四": "高阶培养Ⅰ", "超距辉映管": "高阶培养Ⅱ", "快子遴捡晶格": "高阶培养Ⅲ",
    "象限拟合液": "高阶培养Ⅳ", "三相纳米片": "高阶培养Ⅴ",
    "存续的痕迹": "通行证 / 黄票商店 / 活动（不耗理智）",
    "高阶培养自选箱Ⅰ": "通行证（不耗理智）",
}
GATHER = "采集 / 帝江号仓库（不耗理智）"
GATHERED = {"纯晶多齿叶", "至晶多齿叶", "晶化多齿叶", "受蚀玉化叶", "岩天使叶", "红矛叶",
            "重红柱状菌", "中红柱状菌", "轻红柱状菌", "星门菌", "血菌", "塔罗斯菌",
            "中黯石", "重黯石", "轻黯石", "武陵石", "燎石", "协议纹石"}
# The phone page's sections, in display order: a material family, not a standard, so
# the headings stay put when the standard changes. Rows without a section (the exp
# cards folded into the two exp rows) are not shown as rows.
SECTIONS = ("通用", "高阶素材", "采集", "经验与货币")
HIGH_TIER = {"D96钢样品四", "超距辉映管", "快子遴捡晶格", "象限拟合液", "三相纳米片", "跃迁浆体涂片", "高阶培养自选箱Ⅰ"}
# Skland's own figure, https://game.skland.com/tools/endfield/cost-calculator (quoted below).
LAG_MINUTES = 30
LAG_NOTE = "森空岛的仓库数比游戏里晚，官方养成计算器页面写的是 30 分钟"
# The preview table's lists that carry the full build (stage 4) and the talent-tainted ones.
FORESIGHT_LISTS = ("skNur", "skCol", "skPreItm", "skPreMat", "upAdv", "upCol", "upPre")
FORESIGHT_WITH_TALENTS = {"协议棱柱", "协议棱柱组", "折金票"}
WEAPON_KIND = {"claym": "双手剑", "funnel": "施术单元", "lance": "长柄武器", "pistol": "手铳", "sword": "单手剑"}
WEAPON_TAG_GROUP = "10208"

USE_ELITE, USE_SKILL_UP, USE_SKILL_MASTER, USE_CHAR_LV = "干员精英化", "干员技能升级", "干员技能专精", "干员等级提升"
USE_WEAPON_BREAK, USE_WEAPON_LV, USE_SHARED = "武器突破", "武器等级提升", "多处共用"
USE_ORDER = (USE_ELITE, USE_SKILL_UP, USE_SKILL_MASTER, USE_CHAR_LV, USE_WEAPON_BREAK, USE_WEAPON_LV, USE_SHARED)
# Sections for a build without calculator step rules: by whom it serves, still named by use.
OWNER_CHAR, OWNER_WEAPON = "干员养成", "武器养成"
SKILL_UP_MAX = 9
USE_SOURCE = ("用途按森空岛养成计算器 rules 里每种材料出现在哪一步（精英化各步 charBreak*、技能 2–9 / 10–12 级、武器突破、等级表）；"
              "步骤名取官方百科原文：三相纳米片「用于干员精英化、武器突破、干员技能专精」、至晶多齿叶「作为干员升级等级不高于9级的技能时的消耗素材」、"
              "折金票「干员及武器等级提升」；一种材料用在两步及以上的放「多处共用」，每步用量见 uses")

ORIGIN_CHAPTER = "物品来源"
ORIGIN_GATHER, ORIGIN_STAGE, ORIGIN_OTHER = "采集物", "理智关卡产出", "其它来源"
ORIGIN_SOURCE = ("怎么来取自森空岛百科每种材料词条的「物品来源」原文，逐条：含「采集」的算采集，含「协议空间」的算理智关卡"
                 "（百科「理智」词条：完成协议空间等玩法的战斗后，需要消耗理智领取奖励），其余原文放「其它」；"
                 "kind 按 采集物 → 理智关卡产出 → 其它来源 的先后取第一个有的")
BOX_PER = 2
BOX_SOURCE = ("箱子与可选材料取自森空岛养成计算器 material-list（materialSpecials 的 SELFSELECT 项、priorities 的 RARE 五种）；"
              "一箱开出任选一种 2 个，按官方养成计算器页面脚本（箱数 = ⌈高阶素材总需 ÷ 2⌉，说明句参数 count = 箱数 × 2）")
BOX_RULE = ("用户 2026-09-23 09:05：按不足的资源用资源箱去折算，还不足的标出来说不足，否则算已经充足；"
            "折算时依旧按人数算多少倍")


def section_of(name: str, kind: str) -> str | None:
    if kind != "materials":
        return None                      # exp cards: folded into 干员经验 / 武器经验
    if name in HIGH_TIER:
        return "高阶素材"
    if name in GATHERED:
        return "采集"
    if name == "折金票":
        return "经验与货币"
    return "通用"


# 本机回环测试地址（仅限本地测试桩与本机回环）
_ALLOWED_DOMESTIC_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
# 国产游戏数据与国内基础设施严格域名白名单（默认全拒，仅显式列入的官方/国内域名放行）
_ALLOWED_DOMESTIC_DOMAINS = (
    "yituliu.cn",
    "kurobbs.com",
    "kurogame.com",
    "kurogames.com",
    "aki-game.com",
    "bilibili.com",
    "biliapi.net",
    "hdslb.com",
    "bilivideo.com",
    "biligame.com",
    "hypergryph.com",
    "skland.com",
    "portal101.cn",
    "hycdn.cn",
    "prts.wiki",
    "cnb.cool",
    # 腾讯云 COS 仅收窄至中国大陆地域，严禁放行硅谷/新加坡等海外地域桶
    "cos.ap-shanghai.myqcloud.com",
    "cos.ap-guangzhou.myqcloud.com",
    "cos.ap-beijing.myqcloud.com",
    "cos.ap-nanjing.myqcloud.com",
    "cos.ap-chengdu.myqcloud.com",
    "cos.ap-chongqing.myqcloud.com",
    "auto-mas.top",
    "mirrorchyan.com",
)
# 纵深防御境外黑名单（即使在白名单之外仍作双重兜底拦截，覆盖 GitHub / jsDelivr / 各类代理换皮域）
_FORBIDDEN_OVERSEAS_SUFFIXES = (
    "githubusercontent.com",
    "github.com",
    "github.io",
    "githubassets.com",
    "jsdelivr.net",
    "gh-proxy.com",
    "gh-proxy.org",
    "gh-proxy.net",
    "ghproxy.com",
    "ghproxy.net",
    "ghproxy.cc",
    "ghproxy.org",
    "ghproxy.cn",
    "ghfast.top",
    "ghp.ci",
    "ghps.cc",
)
_FORBIDDEN_OVERSEAS_LABEL_TOKENS = (
    "ghproxy",
    "gh-proxy",
)
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_MAX_DOMESTIC_REDIRECTS = 10


class ForbiddenOverseasError(ValueError):
    """运行期硬护栏异常：地址不在国内允许名单内或命中境外/代理域名（含重定向目标）时立即阻断，不做重试。"""


def _matches_overseas_blocklist(host: str) -> bool:
    """纵深防御：检查规范化后的主机名是否命中已知境外或 GitHub 代理黑名单。"""
    if any(host == suf or host.endswith("." + suf) for suf in _FORBIDDEN_OVERSEAS_SUFFIXES):
        return True
    labels = host.split(".")
    return any(tok in lbl for lbl in labels for tok in _FORBIDDEN_OVERSEAS_LABEL_TOKENS)


_VALID_DOMESTIC_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _extract_clean_authority(raw: str) -> str:
    """在解析主机名前截取 URL 原始 authority 段；含反斜杠、%2f/%5c 或任意百分号编码、@ 与控制字符一律拒收。"""
    sep = raw.find("://")
    if sep <= 0:
        return ""
    rest = raw[sep + 3 :]
    end = len(rest)
    for mark in ("/", "?", "#"):
        idx = rest.find(mark)
        if 0 <= idx < end:
            end = idx
    auth = rest[:end]
    if not auth or "\\" in auth or "%" in auth or "@" in auth:
        return ""
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in auth):
        return ""
    return auth


def _decode_utf8_body(raw: bytes) -> str:
    """将远端响应字节按 UTF-8 解码；遇到坏字节抛出纯中文 ValueError（通过 texts.plain() 门禁）。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("返回内容编码损坏，无法按文本解析") from exc


def is_allowed_domestic_url(url: str) -> bool:
    """严格国内域名白名单校验（默认全拒）：仅允许 http/https 且主机名落在国内白名单或本机回环内。

    - 解析主机名前先核验原始 authority：拒绝反斜杠 `\\`、百分号编码 `%2f`/`%5c` 等、userinfo `@` 与控制字符；
    - 拒绝非 http/https 协议、非法端口、全角句点等非 ASCII 字符与畸形主机名；
    - 腾讯云 COS 仅放行中国大陆六大地域（上海/广州/北京/南京/成都/重庆），拒绝海外地域；
    - 叠加境外黑名单作纵深防御，未在白名单内的任意未知外部域一律判为不允许。
    """
    raw = str(url or "").strip()
    if not raw or not _extract_clean_authority(raw):
        return False
    try:
        parts = urllib.parse.urlsplit(raw)
        _ = parts.port
    except ValueError:
        return False
    if (parts.scheme or "").lower() not in ("http", "https"):
        return False
    if parts.username is not None or parts.password is not None or "@" in (parts.netloc or ""):
        return False
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in host):
        return False
    if _matches_overseas_blocklist(host):
        return False
    if host in _ALLOWED_DOMESTIC_LOOPBACK:
        return True
    if not _VALID_DOMESTIC_HOST_RE.fullmatch(host):
        return False
    return any(host == dom or host.endswith("." + dom) for dom in _ALLOWED_DOMESTIC_DOMAINS)


def _is_forbidden_overseas(url: str) -> bool:
    """运行期硬护栏：凡非空地址不在国内白名单内一律视为禁连（含未知境外域与 GitHub 代理换皮站）。"""
    raw = str(url or "").strip()
    if not raw:
        return False
    return not is_allowed_domestic_url(raw)


def _is_offline_mock_stub_url(url: str) -> bool:
    """仅当单测已替换 urllib.request.urlopen 时，放行离线单测占位地址（如 *.invalid 或单标签桩名）。"""
    raw = str(url or "").strip()
    if not raw or not _extract_clean_authority(raw):
        return False
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if (parts.scheme or "").lower() not in ("http", "https"):
        return False
    if parts.username is not None or parts.password is not None or "@" in (parts.netloc or ""):
        return False
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in host):
        return False
    if _matches_overseas_blocklist(host):
        return False
    return host == "invalid" or host.endswith(".invalid") or "." not in host


def _build_email_headers(httpx_headers, *, drop_content_encoding: bool = False) -> email.message.Message:
    """把 httpx 响应头转为标准 email.message.Message（兼容 urllib / skland / selfcheck 读法）。"""
    msg = email.message.Message()
    for k, v in httpx_headers.multi_items():
        if drop_content_encoding and k.lower() == "content-encoding":
            continue
        msg.add_header(k, v)
    return msg


def _translate_httpx_error(exc: Exception) -> Exception:
    """把 httpx 底层网络异常转为标准库等价异常，保持上层瞬态重试与报错分类完全一致。"""
    import httpx  # noqa: PLC0415

    if isinstance(exc, httpx.TimeoutException):
        return TimeoutError(str(exc))
    if isinstance(exc, httpx.RemoteProtocolError):
        cause = getattr(exc, "__cause__", None)
        if isinstance(cause, ConnectionError):
            return cause
        return http.client.IncompleteRead(b"")
    if isinstance(exc, (httpx.NetworkError, httpx.ProxyError, httpx.ProtocolError)):
        cause = getattr(exc, "__cause__", None)
        if isinstance(cause, (TimeoutError, ConnectionError)):
            return cause
        return urllib.error.URLError(exc)
    return urllib.error.URLError(exc)


class _HttpxResponse:
    """兼容 urllib 响应接口的 httpx 流式响应包装器（支持 with / read / read1 / status / headers / peer_ip）。"""

    def __init__(self, client, stream_cm, resp):
        self._client = client
        self._stream_cm = stream_cm
        self._resp = resp
        self.status = int(resp.status_code)
        self.code = self.status
        self.url = str(resp.url)
        # httpx 的 iter_bytes/read 已自动解压 gzip/deflate，去掉 Content-Encoding 防止上层重复解压
        self.headers = _build_email_headers(resp.headers, drop_content_encoding=True)
        ns = resp.extensions.get("network_stream")
        self._sock = ns.get_extra_info("socket") if ns is not None else None
        self.peer_ip = ""
        if self._sock is not None:
            try:
                peer = self._sock.getpeername()
                if peer:
                    self.peer_ip = str(peer[0])
            except OSError:
                pass
        # chunk_size=None 保证每个网络包到达立刻产出，供 maintenance 慢速滴流超时即时截断
        self._iter = resp.iter_bytes()
        self._buf = bytearray()
        self._closed = False

    def isclosed(self) -> bool:
        return self._closed

    def read1(self, _size: int = 65536) -> bytes:
        if self._closed:
            return b""
        if self._buf:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        import httpx  # noqa: PLC0415

        try:
            return next(self._iter, b"")
        except httpx.HTTPError as exc:
            raise _translate_httpx_error(exc) from exc

    def read(self, amt: int = -1) -> bytes:
        if self._closed:
            return b""
        import httpx  # noqa: PLC0415

        try:
            if amt is None or amt < 0:
                parts = [bytes(self._buf)] if self._buf else []
                self._buf.clear()
                parts.extend(self._iter)
                return b"".join(parts)
            while len(self._buf) < amt:
                chunk = next(self._iter, b"")
                if not chunk:
                    break
                self._buf.extend(chunk)
            out = bytes(self._buf[:amt])
            del self._buf[:amt]
            return out
        except httpx.HTTPError as exc:
            raise _translate_httpx_error(exc) from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._stream_cm.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 - 关闭清理阶段绝不掩盖业务异常
            pass
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _attach_pinned_backend(
    client,
    pin_host: str,
    pin_ip: str = "",
    peer_out: "list[str] | None" = None,
) -> None:
    """在 httpx 直连传输层挂接 IP 拨号/观测后端（保留原 Host 与 TLS SNI；失败前也记录实际尝试对端 IP）。"""
    import httpcore  # noqa: PLC0415

    class _TrackedSyncBackend(httpcore.SyncBackend):
        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            use_pin = bool(pin_ip) and bool(pin_host) and (host or "").lower() == pin_host
            target = pin_ip if use_pin else host
            if use_pin and peer_out is not None:
                peer_out[0] = pin_ip
            stream = super().connect_tcp(
                target, port, timeout=timeout,
                local_address=local_address, socket_options=socket_options,
            )
            if peer_out is not None and not peer_out[0]:
                sock = stream.get_extra_info("socket")
                if sock is not None:
                    try:
                        peer = sock.getpeername()
                        if peer:
                            peer_out[0] = str(peer[0])
                    except OSError:
                        pass
            return stream

    pool = getattr(getattr(client, "_transport", None), "_pool", None)
    if pool is not None:
        pool._network_backend = _TrackedSyncBackend()
    elif pin_ip:
        log.debug("国内请求无法绑定指定边缘 IP（%s -> %s）：当前传输层不含直连连接池", pin_host, pin_ip)
        log.warning("国内请求无法切到指定线路地址，改按默认线路请求")


class _DomesticRedirectHandler(urllib.request.HTTPRedirectHandler):
    """兼容旧 urllib 调用方的防境外重定向护栏：对每次 3xx 跳转目标复查国内白名单。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = str(newurl or "").strip()
        if not is_allowed_domestic_url(target):
            try:
                fp.close()
            except Exception:  # noqa: BLE001
                pass
            log.debug("重定向目标不在国内允许名单内，已按规则拦截：%s", target)
            raise ForbiddenOverseasError("重定向地址不在国内允许名单内，已按规则拦截")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_domestic_url(
    req: urllib.request.Request | str,
    timeout: float = 30,
    *,
    opener=None,
    handlers=(),
    pin_ip: str = "",
    peer_out: "list[str] | None" = None,
):
    """统一国内游戏数据 HTTP(S) 拉取入口（基于 httpx + 严格国内域名白名单 + 逐跳重定向拦截）。

    - 同时接受 `str` 与 `urllib.request.Request`；
    - 首跳与任意 301/302/303/307/308 跳转目标在建连/发 CONNECT 之前一律按国内白名单复查，
      未列入白名单立即抛出纯中文 `ForbiddenOverseasError` 且零重试；
    - 支持 `pin_ip` 指定边缘节点 IP（保留 Host 与 TLS SNI）及 `peer_out` 传出实际连接 IP（含失败前）；
    - 若单测替换了 `urllib.request.urlopen`（或显式传入自定义 `opener`），仍走测试替身。
    """
    _ = handlers  # 保留参数签名兼容既有调用方；httpx 路径内置逐跳白名单校验
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    base = opener if opener is not None else urllib.request.urlopen
    if peer_out is not None and pin_ip:
        peer_out[0] = pin_ip
    if not netretry.is_real_urlopen(base):
        if not is_allowed_domestic_url(url) and not _is_offline_mock_stub_url(url):
            log.debug("请求地址不在国内允许名单内，已按规则拦截：%s", url)
            raise ForbiddenOverseasError("地址不在国内允许名单内，已按规则拦截")
        resp = base(req, timeout=timeout)
        if peer_out is not None and not peer_out[0]:
            ip = netretry.response_peer_ip(resp)
            if ip:
                peer_out[0] = ip
        return resp

    if not is_allowed_domestic_url(url):
        log.debug("请求地址不在国内允许名单内，已按规则拦截：%s", url)
        raise ForbiddenOverseasError("地址不在国内允许名单内，已按规则拦截")

    import httpx  # noqa: PLC0415

    method = req.get_method() if isinstance(req, urllib.request.Request) else "GET"
    headers = dict(req.header_items()) if isinstance(req, urllib.request.Request) else {}
    if not any(k.lower() == "connection" for k in headers):
        headers["Connection"] = "close"
    content = req.data if isinstance(req, urllib.request.Request) else None
    pin_host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")

    client = httpx.Client(follow_redirects=False, trust_env=True, timeout=httpx.Timeout(timeout))
    if (pin_ip and pin_host) or peer_out is not None:
        _attach_pinned_backend(client, pin_host, pin_ip, peer_out=peer_out)

    cur_url = url
    cur_method = method
    cur_headers = dict(headers)
    cur_content = content
    try:
        for _hop in range(_MAX_DOMESTIC_REDIRECTS + 1):
            stream_cm = client.stream(cur_method, cur_url, headers=cur_headers, content=cur_content)
            resp = stream_cm.__enter__()
            status = int(resp.status_code)
            if status in _REDIRECT_CODES and resp.headers.get("location"):
                loc = resp.headers["location"].strip()
                stream_cm.__exit__(None, None, None)
                next_url = urllib.parse.urljoin(cur_url, loc)
                if not is_allowed_domestic_url(next_url):
                    log.debug("重定向目标不在国内允许名单内，已按规则拦截：%s", next_url)
                    raise ForbiddenOverseasError("重定向地址不在国内允许名单内，已按规则拦截")
                old_origin = (urllib.parse.urlsplit(cur_url).scheme.lower(),
                              (urllib.parse.urlsplit(cur_url).netloc or "").lower())
                new_origin = (urllib.parse.urlsplit(next_url).scheme.lower(),
                              (urllib.parse.urlsplit(next_url).netloc or "").lower())
                if old_origin != new_origin:
                    cur_headers = {
                        k: v for k, v in cur_headers.items()
                        if k.lower() not in ("authorization", "cookie", "host")
                    }
                if status == 303 or (status in (301, 302) and cur_method.upper() == "POST"):
                    cur_method = "GET"
                    cur_content = None
                    cur_headers = {
                        k: v for k, v in cur_headers.items()
                        if k.lower() not in ("content-length", "content-type")
                    }
                cur_url = next_url
                continue
            if status >= 400:
                try:
                    err_body = resp.read()
                finally:
                    stream_cm.__exit__(None, None, None)
                hdrs = _build_email_headers(resp.headers, drop_content_encoding=True)
                client.close()
                raise urllib.error.HTTPError(
                    cur_url, status, resp.reason_phrase or "", hdrs, io.BytesIO(err_body),
                )
            return _HttpxResponse(client, stream_cm, resp)
        raise urllib.error.URLError("重定向次数过多")
    except ForbiddenOverseasError:
        client.close()
        raise
    except urllib.error.HTTPError:
        raise
    except httpx.HTTPError as exc:
        client.close()
        raise _translate_httpx_error(exc) from exc
    except Exception:
        client.close()
        raise


def _is_retryable_needtable_error(exc: BaseException) -> bool:
    """判定需求表网络调用是否可重试：仅放行 HTTP 5xx 与网络/超时/协议瞬态异常，严禁重试鉴权错、格式错与 4xx。"""
    if isinstance(exc, ForbiddenOverseasError):
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return isinstance(
        exc,
        (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException),
    )


def _retry(fn, tries=4, wait=2):
    """Tokyo -> Shanghai wobbles; a first TLS handshake timing out is routine. A 4xx or
    ForbiddenOverseasError is raised at once without retry (dispatch relay-opt-round3-1108 O-03)."""
    attempts = max(1, int(tries))
    try:
        from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_fixed  # noqa: PLC0415
    except ImportError:
        Retrying = None  # type: ignore[assignment]
        retry_if_exception = stop_after_attempt = wait_fixed = None  # type: ignore[assignment]
    if Retrying is None:
        last = None
        for i in range(attempts):
            try:
                return fn()
            except Exception as e:
                if not _is_retryable_needtable_error(e):
                    raise
                last = e
                if i < attempts - 1:
                    time.sleep(wait)
        raise last  # type: ignore[misc]
    retrying = Retrying(
        stop=stop_after_attempt(attempts),
        wait=wait_fixed(wait),
        retry=retry_if_exception(_is_retryable_needtable_error),
        sleep=lambda s: time.sleep(s),
        reraise=True,
    )
    return retrying(fn)


class RulesSource:
    """Where responses come from: Skland live (plus the two mirrors), or a directory
    of saved ones. Wiki entries (`wiki-item-<id>`) share one fixture file,
    `wiki-items.json`, keyed by id; wiki documents (`wiki-doc-<id>`) likewise share
    `wiki-docs.json`. MaaEnd's essence files come from the installed MaaEnd when
    `maaend_dir` has them (`get_maaend`). Every answer is kept for the rest of the
    build (`_memo`): the second standard reads the same catalog, material-list and
    物品来源 entries as the first, and asks Skland for none of them again."""

    MERGED = {"wiki-item-": "wiki-items.json", "wiki-doc-": "wiki-docs.json", "wiki-origin-": "wiki-origins.json"}

    def __init__(self, offline: Path | None, save: Path | None, token: str = "",
                 maaend_dir: Path | None = None, state_dir: Path | None = None):
        """在线模式需传森空岛令牌 `token`；`maaend_dir` 指向游戏机已装 MaaEnd 根目录；
        `state_dir` 可选，用于查找本地缓存的超前预览表（零海外请求）。"""
        self.offline, self.save = offline, save
        self.maaend_dir = Path(maaend_dir) if maaend_dir else None
        self.state_dir = Path(state_dir) if state_dir else None
        self.cred = None
        self._memo: dict = {}
        # Where each MaaEnd file came from (fixture name -> words for `essence.source`).
        self.maaend_from: dict[str, str] = {}
        if offline is None:
            from ark_relay.core import skland  # noqa: PLC0415 - only the live path needs it
            self.skland = skland
            if not token:
                raise RuntimeError("没有森空岛令牌（SKLAND_TOKEN）")
            self.cred = _retry(lambda: skland.refresh(skland.login(token)))

    def _store(self, name: str, kept) -> None:
        if self.save is None:
            return
        self.save.mkdir(parents=True, exist_ok=True)
        for prefix, fname in self.MERGED.items():
            if name.startswith(prefix):
                p = self.save / fname
                allitems: dict = {}
                if p.exists():
                    try:
                        loaded = json.loads(p.read_text(encoding="utf-8"))
                        allitems = loaded if isinstance(loaded, dict) else {}
                    except (OSError, ValueError):
                        log.debug("需求表夹具文件 %s 读取失败", fname)
                        log.warning("需求表本地记录读取失败，按空重建", exc_info=True)
                allitems[name[len(prefix):]] = kept
                atomic_write_text(p, json.dumps(allitems, ensure_ascii=False, separators=(",", ":")))
                return
        atomic_write_text(
            self.save / f"{name}.json",
            json.dumps(kept, ensure_ascii=False, separators=(",", ":")),
        )

    def _load(self, name: str):
        for prefix, fname in self.MERGED.items():
            if name.startswith(prefix):
                p = self.offline / fname
                if not p.exists():
                    raise FileNotFoundError(f"fixture missing: {p}")
                d = json.loads(p.read_text(encoding="utf-8"))
                if name[len(prefix):] not in d:
                    raise KeyError(f"fixture {fname} has no entry {name}")
                return d[name[len(prefix):]]
        p = self.offline / f"{name}.json"
        if not p.exists():
            raise FileNotFoundError(f"fixture missing: {p}")
        return json.loads(p.read_text(encoding="utf-8"))

    def get(self, name: str, path: str, query: str = "", trim=None) -> dict:
        """One Skland response, by fixture name, in the trimmed shape `build()` reads
        (the same shape is what `--offline` reads back)."""
        if name in self._memo:
            return self._memo[name]
        if self.offline is not None:
            self._memo[name] = self._load(name)
            return self._memo[name]
        url = f"{ZONAI}{path}" + (f"?{query}" if query else "")
        tried_ips: set[str] = set()
        pin = [""]

        def once():
            req = urllib.request.Request(url, headers=self.skland.sign_headers(self.cred, url))
            peer_box = [""]
            try:
                with open_domestic_url(
                    req, timeout=30, pin_ip=pin[0], opener=urllib.request.urlopen,
                    peer_out=peer_box,
                ) as r:
                    if not peer_box[0]:
                        peer_box[0] = netretry.response_peer_ip(r)
                    raw = r.read()
            except Exception as exc:
                if netretry.transient(exc):
                    alt = netretry.next_cdn_ip(url, tried_ips, peer_box[0], pin[0],
                                               opener=urllib.request.urlopen)
                    pin[0] = alt
                    if alt:
                        log.info("需求表读 %s 失败（%s: %s），下次重试换地址 %s",
                                 path, type(exc).__name__, exc, alt)
                raise
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return json.loads(_decode_utf8_body(raw))

        d = _retry(once)
        if not isinstance(d, dict):
            raise RuntimeError(f"{path} 返回的不是对象")
        if d.get("code") not in (0, None):
            raise RuntimeError(f"{path} → code {d.get('code')} {d.get('message')}")
        if "data" not in d:
            raise RuntimeError(f"{path} 应答缺少内容")
        # The trimmed shape is the one `build()` reads, live and offline alike.
        data = trim(d["data"]) if trim else d["data"]
        self._store(name, data)
        self._memo[name] = data
        return data

    def _resolve_maaend_file(self, rel: str) -> Path | None:
        """在游戏机本机 MaaEnd 目录查找相对路径文件：优先 <maaend_dir>/assets/<rel>，其次平铺 <maaend_dir>/<rel>。"""
        base = getattr(self, "maaend_dir", None)
        if not base:
            return None
        base = Path(base)
        rel_clean = str(rel or "").lstrip("/")
        cands = [base / "assets" / rel_clean, base / rel_clean]
        if rel_clean.startswith("assets/"):
            cands.insert(0, base / rel_clean)
            cands.append(base / rel_clean[len("assets/"):])
        for p in cands:
            if p.is_file():
                return p
        return None

    def _resolve_local_foresight(self) -> Path | None:
        """查找本机客户端或本地状态目录缓存的超前预览表 ForesightCharGrowthTable.json（零外网）。"""
        cands: list[Path] = []
        sd = getattr(self, "state_dir", None)
        if sd:
            sd_p = Path(sd)
            cands.extend([
                sd_p / "needtable" / FORESIGHT_LOCAL_FILE,
                sd_p / FORESIGHT_LOCAL_FILE,
            ])
        md = getattr(self, "maaend_dir", None)
        if md:
            md_p = Path(md)
            cands.extend([
                md_p / "assets" / "TableCfg" / FORESIGHT_LOCAL_FILE,
                md_p / "TableCfg" / FORESIGHT_LOCAL_FILE,
                md_p / "data" / FORESIGHT_LOCAL_FILE,
            ])
        for p in cands:
            if p.is_file():
                return p
        return None

    def get_url(self, name: str, url: str, trim=None, loads=json.loads) -> dict:
        """读取辅助 JSON 数据（本机文件、本地缓存或国内可达地址），严禁发出海外 GitHub/jsDelivr 请求。

        保留原有函数签名以兼容全部调用方与离线测试：
        - 离线夹具模式（offline != None）：仍走已保存的本地夹具；
        - local://maaend/... 或 client-item-names：直读游戏机本机 <maaend_dir> 的 zh_cn.json（0 外网）；
        - local://foresight/... 或 client-foresight：优先读本机客户端/本地缓存预览表，无缓存时优雅返回 {}；
        - 本地文件路径：直接读盘；
        - 国内 http(s) 地址：经海外域名硬护栏校验后直接请求。
        """
        if name in self._memo:
            return self._memo[name]
        if self.offline is not None:
            self._memo[name] = self._load(name)
            return self._memo[name]

        raw_url = str(url or "").strip()
        if raw_url.startswith("local://maaend/") or (name == "client-item-names" and not raw_url.startswith(("http://", "https://"))):
            rel = raw_url[len("local://maaend/"):] if raw_url.startswith("local://maaend/") else ITEM_NAMES_REL
            f = self._resolve_maaend_file(rel)
            if f is None:
                md = getattr(self, "maaend_dir", None)
                raise FileNotFoundError(
                    f"本机 MaaEnd 目录未配置或缺少 {rel}（maaend_dir={md!r}），禁止绕海外拉取"
                )
            data = loads(f.read_text(encoding="utf-8"))
        elif raw_url.startswith("local://foresight/") or (name == "client-foresight" and not raw_url.startswith(("http://", "https://"))):
            f = self._resolve_local_foresight()
            if f is None:
                log.info("需求表：本机未找到 %s 本地预览缓存，按未收录优雅跳过（不连海外源）", FORESIGHT_LOCAL_FILE)
                data = {}
            else:
                data = loads(f.read_text(encoding="utf-8"))
        elif not raw_url.startswith(("http://", "https://")):
            fp = Path(raw_url)
            if not fp.is_file():
                raise FileNotFoundError(f"本地数据文件不存在：{fp}")
            data = loads(fp.read_text(encoding="utf-8"))
        else:
            if not is_allowed_domestic_url(raw_url):
                log.debug("需求表请求地址不在国内允许名单内，已按规则拦截：%s", raw_url)
                raise ForbiddenOverseasError("地址不在国内允许名单内，已按规则拦截")

            def once():
                req = urllib.request.Request(raw_url, headers={"User-Agent": "ark-need-table"})
                with open_domestic_url(req, timeout=30, opener=urllib.request.urlopen) as r:
                    return loads(_decode_utf8_body(r.read()))

            data = _retry(once, tries=2)

        data = trim(data) if trim else data
        self._store(name, data)
        self._memo[name] = data
        return data

    def get_maaend(self, what: tuple[str, str], trim=None) -> dict:
        """读取本机已安装 MaaEnd 的数据文件（what = (夹具名, MaaEnd 内相对路径)）。

        仅读本机 <maaend_dir>/assets/<rel> 或 <maaend_dir>/<rel>（支持 JSONC 注释）；
        本机目录缺失或文件不存在时直接抛出 FileNotFoundError，绝不静默去爬海外 GitHub。
        """
        name, rel = what
        if name in self._memo:
            return self._memo[name]
        from ark_relay.core.mastercfg import jsonc  # noqa: PLC0415 - only this read needs it
        if self.offline is not None:
            self.maaend_from[name] = "保存的应答"
            return self.get_url(name, "")
        f = self._resolve_maaend_file(rel)
        if f is None:
            md = getattr(self, "maaend_dir", None)
            raise FileNotFoundError(
                f"本机 MaaEnd 目录未配置或缺少文件 {rel}（maaend_dir={md!r}），不再绕 GitHub 拉取"
            )
        data = jsonc(f)
        data = trim(data) if trim else data
        self._store(name, data)
        self._memo[name] = data
        self.maaend_from[name] = "游戏机上装着的 MaaEnd"
        return data


# ── trims: what each response is cut down to when saved as a fixture ──────────

def _weapon_tags(d: dict, subtype: str) -> dict[str, str]:
    """tag id -> weapon type name of `subtype`'s 「武器」 tag group (absent in fixtures saved before 2026-10-14)."""
    sub = next((s for s in d["catalog"][0]["typeSub"] if s["name"] == subtype), {})
    return sub.get("weaponTags") or {}


def _catalog_items(d: dict, subtype: str) -> list[dict]:
    return next((s for s in d["catalog"][0]["typeSub"] if s["name"] == subtype), {"items": []})["items"]


def trim_catalog(d: dict) -> dict:
    """干员 and 武器 with their tags; every other subtype only as id -> name (the
    material cards in wiki documents point at 物品 / 贵重品库 entries by id)."""
    out = {"catalog": [{"typeSub": []}]}
    for sub in d["catalog"][0]["typeSub"]:
        if sub["name"] in ("干员", "武器"):
            tags = next((g.get("children") or [] for g in sub.get("filterTagTree") or [] if g.get("id") == WEAPON_TAG_GROUP), [])
            out["catalog"][0]["typeSub"].append({"name": sub["name"], "weaponTags": {t["id"]: t["name"] for t in tags}, "items": [
                {"itemId": it["itemId"], "name": it["name"], "publishedAtTs": it.get("publishedAtTs"),
                 "brief": {"dotType": it["brief"].get("dotType"), "subTypeList": it["brief"].get("subTypeList", [])}}
                for it in sub["items"]]})
        else:
            out["catalog"][0]["typeSub"].append({"name": sub["name"], "items": [
                {"itemId": it["itemId"], "name": it["name"]} for it in sub["items"]]})
    return out


def wiki_attrs(item: dict) -> dict:
    """The label/value attribute table of a wiki entry (上线时间, 类型, 主要获取方式, …)."""
    out = {}

    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("label"), str) and "value" in o:
                out[o["label"]] = o["value"]
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(item.get("document"))
    return out


def trim_wiki_item(d: dict) -> dict:
    it = d.get("item") or {}
    a = wiki_attrs(it)
    return {"item": {"itemId": it.get("itemId"), "name": it.get("name"), "publishedAtTs": it.get("publishedAtTs"),
                     "attrs": {k: a[k] for k in ("上线时间", "主要获取方式", "类型") if k in a}}}


def trim_wiki_doc(d: dict) -> dict:
    """A wiki entry's document cut down to what `material_cards()` reads: the chapter
    -> widget titles, each widget's tab -> document ids, and each document's
    `entry` cards (wiki item id + count)."""
    doc = (d.get("item") or {}).get("document") or {}
    widgets = {}
    for wid, w in (doc.get("widgetCommonMap") or {}).items():
        tabs = {tab: v.get("content") for tab, v in (w.get("tabDataMap") or {}).items() if isinstance(v, dict) and v.get("content")}
        if tabs:
            widgets[wid] = {"tabDataMap": {tab: {"content": c} for tab, c in tabs.items()}}
    docs = {}
    for docid, dd in (doc.get("documentMap") or {}).items():
        cards = []
        for b in (dd.get("blockMap") or {}).values():
            if isinstance(b.get("text"), dict):
                for el in b["text"].get("inlineElements") or []:
                    if el.get("kind") == "entry" and (el.get("entry") or {}).get("showType") == "card-big":
                        cards.append({"id": str(el["entry"]["id"]), "count": int(el["entry"].get("count") or 0)})
        if cards:
            docs[docid] = {"cards": cards}
    return {"item": {"itemId": (d.get("item") or {}).get("itemId"), "name": (d.get("item") or {}).get("name"),
                     "document": {"chapterGroup": [{"title": g.get("title"), "widgets": [
                         {"id": w.get("id"), "title": w.get("title")} for w in g.get("widgets") or []]}
                         for g in doc.get("chapterGroup") or []],
                         "widgetCommonMap": widgets, "documentMap": docs}}}


def trim_search_chars(d: dict) -> dict:
    return {"chars": [{"id": c["id"], "name": c["name"], "rarity": c.get("rarity"), "weaponType": c.get("weaponType")}
                      for c in d.get("chars", [])]}


def trim_search_weapons(d: dict) -> dict:
    return {"weapons": [{"id": w["id"], "name": w["name"]} for w in d.get("weapons", [])]}


def trim_rules(d: dict) -> dict:
    """A rules response without `talents` (excluded from the caliber); the level
    tables stay, they are what gold / exp come from."""
    out = dict(d)
    out["chars"] = [{k: v for k, v in c.items() if k != "talents"} for c in d.get("chars", [])]
    return out


def trim_foresight(d: dict) -> dict:
    """Only the highest stage of every entry, plus its weapon ids."""
    out = {}
    for cid, e in d.items():
        st = e.get("stageMaterials") or {}
        top = str(max(int(k) for k in st)) if st else ""
        out[cid] = {"charId": e.get("charId", cid), "rarity": e.get("rarity"), "weaponIds": e.get("weaponIds") or [],
                    "stageMaterials": {top: st[top]} if top else {}}
    return out


def trim_item_names(d: dict) -> dict:
    """MaaEnd's `iconRecognition.name.<item id>` strings, for the preview table's ids."""
    return {k[len("iconRecognition.name."):]: v for k, v in d.items()
            if k.startswith("iconRecognition.name.item_")}


def trim_essence_weapons(d: dict) -> dict:
    """weapons_output.json: weapon code -> its Chinese name and three Chinese skill strings."""
    return {code: {"name": str((w.get("names") or {}).get("CN") or ""), "skills": list((w.get("skills") or {}).get("CN") or []),
                   "type": w.get("weapon_type", ""), "rarity": w.get("rarity")}
            for code, w in d.items() if isinstance(w, dict)}


def trim_essence_pools(d: dict) -> dict:
    """skill_pools.json: slot1 / slot2 / slot3 -> [{id, cn}]."""
    return {slot: [{"id": int(e["id"]), "cn": str(e.get("cn") or "")} for e in d.get(slot) or []]
            for slot in ("slot1", "slot2", "slot3")}


def trim_essence_locations(d: list) -> list:
    """locations.json: each energy point's name and the 附加 / 技能 term ids it drops."""
    return [{"name": str(e.get("name") or ""), "slot2_ids": [int(x) for x in e.get("slot2_ids") or []],
             "slot3_ids": [int(x) for x in e.get("slot3_ids") or []]} for e in d]


def trim_essence_matcher(d: dict) -> dict:
    """matcher_config.json: only its data version."""
    return {"data_version": str(d.get("data_version") or "")}


def trim_essence_target(d: dict) -> dict:
    """Target.json (目标选择): every checkbox option -> its case names, the weapon codes it can farm."""
    return {k: [c.get("name") for c in v.get("cases") or []] for k, v in (d.get("option") or {}).items()
            if isinstance(v, dict) and v.get("type") == "checkbox"}


def trim_essence_names(d: dict) -> dict:
    """MaaEnd's `option.AutoEssenceSkill.s<slot>_<id>` strings: the essence terms' own names."""
    pre = "option.AutoEssenceSkill."
    return {k[len(pre):]: v for k, v in d.items() if k.startswith(pre)}


# ── essence advice (the docstring's section) ──────────────────────────────────

def essence_terms(skills: list, pools: dict, names: dict) -> list[dict] | None:
    """A weapon's three skill strings as essence terms, or None when one does not match:
    the text before `·`, matched to its slot's pool by the longest pool name it starts with
    (MaaEnd's cleanDisplayToCanonical), named by MaaEnd's option string for that term."""
    out = []
    for i, text in enumerate(skills[:3]):
        core = str(text).split("·")[0].strip()
        hit = max((e for e in pools.get(f"slot{i + 1}") or [] if e["cn"] and core.startswith(e["cn"])),
                  key=lambda e: len(e["cn"]), default=None)
        if hit is None:
            return None
        tid = f"s{i + 1}_{hit['id']}"
        out.append({"slot": ESSENCE_SLOTS[i], "id": tid, "name": names.get(tid) or core})
    return out if len(out) == 3 else None


def _essence(src: RulesSource, weapon: str, out: dict) -> None:
    weapons = src.get_maaend(ESSENCE_WEAPONS, trim_essence_weapons)
    out["dataVersion"] = src.get_maaend(ESSENCE_MATCHER, trim_essence_matcher).get("data_version", "")
    hits = [(code, w) for code, w in weapons.items() if w.get("name") == weapon]
    if len(hits) != 1:
        out["reason"] = (f"MaaEnd 的基质数据（数据版本 {out['dataVersion'] or '未知'}）里"
                         + (f"还没有{weapon}" if not hits else f"有 {len(hits)} 把叫{weapon}的武器，不猜是哪把"))
        return
    code, w = hits[0]
    out["code"] = code
    terms = essence_terms(w.get("skills") or [], src.get_maaend(ESSENCE_POOLS, trim_essence_pools),
                          src.get_maaend(ESSENCE_NAMES, trim_essence_names))
    if terms is None:
        out["reason"] = f"MaaEnd 的基质数据里{weapon}的词条 {w.get('skills')} 对不上它的词条表"
        return
    s2, s3 = (int(t["id"].split("_")[1]) for t in terms[1:])
    points = [{"name": e["name"].split("·")[-1], "full": e["name"]}
              for e in src.get_maaend(ESSENCE_LOCATIONS, trim_essence_locations)
              if s2 in e["slot2_ids"] and s3 in e["slot3_ids"]]
    in_target = any(code in cases for cases in src.get_maaend(ESSENCE_TARGET, trim_essence_target).values())
    t1, t2, t3 = (t["name"] for t in terms)
    # The two option texts MaaEnd shows for a point's pre-engraving: 「选择 3 项基础属性」 and
    # 「选择 1 项该地区可用的附加属性或技能属性」 (option.AutoEssenceLocationSlot1 / Secondary).
    # Target mode (plan_action.go TargetPlanAction): only ticked weapons with no matching essence
    # in the bag count; the plan that covers the most of them wins (plan.go SelectBestPlan), and
    # with none left the task ends - so ticking only this weapon is what makes it farm for it.
    out.update(terms=terms, points=points, inMaaEndTarget=in_target,
               engrave=f"预刻写：基础属性选 3 项（含{t1}），附加 / 技能属性固定{t2}或{t3}" if points else "",
               maaend=(f"MaaEnd「基质刷取」切到「目标选择」、只勾{weapon}：它自己挑地方、自己预刻写，背包里有了对得上的基质就停"
                       if in_target else f"MaaEnd「目标选择」里还没有{weapon}，只能照上面的地方手动刷"),
               reason="" if points else f"没有一处能量淤积点同时出{t2}和{t3}")


def essence_advice(src: RulesSource, weapon: str) -> dict:
    """`standards[].weapon.essence` (the docstring's section). Never raises: whatever is
    missing leaves `terms` / `points` null and says why in `reason`."""
    out = {"weapon": weapon, "code": "", "terms": None, "points": None, "engrave": "", "inMaaEndTarget": False,
           "maaend": "", "dataVersion": "", "source": "", "reason": ""}
    try:
        _essence(src, weapon, out)
    except Exception as e:  # noqa: BLE001 - advice is optional; the need table must still ship
        log.debug("需求表：读取 %s 的 MaaEnd 基质数据失败（%s: %s）", weapon, type(e).__name__, e)
        log.warning("需求表：读取 %s 的终末地基质数据失败", weapon, exc_info=True)
        out.update(terms=None, points=None, reason=f"读不到 MaaEnd 的基质数据：{type(e).__name__}: {e}")
    where = "、".join(dict.fromkeys(src.maaend_from.values())) or "无"
    out["source"] = ("词条和能量淤积点取自 MaaEnd 的 data/EssenceFilter（weapons_output / skill_pools / locations），"
                     f"词条名取自 MaaEnd 界面文字，「目标选择」能勾哪些武器取自它的 Target.json；来自{where}")
    return out


# ── the arithmetic ────────────────────────────────────────────────────────────

def material_table(mat: dict) -> dict[str, dict]:
    """id -> {name, rarity, icon, exp, kind} for all 40 materials, names stripped."""
    out = {}
    for kind in ("charExpMaterials", "weaponExpMaterials", "materials"):
        for mid, m in mat[kind].items():
            out[mid] = {"name": str(m.get("name", "")).strip(),
                        "rarity": int(m["rarity"]["value"]) if m.get("rarity") else None,
                        "icon": m.get("icon", ""), "exp": int(m.get("exp") or 0), "kind": kind}
    return out


def self_select_box(raw: dict, mat: dict[str, dict]) -> dict | None:
    """games[].box: the first SELFSELECT item (the calculator takes the first too) and
    the RARE materials it opens into; None when material-list names neither."""
    sel = [s["id"] for s in raw.get("materialSpecials") or [] if str(s.get("type", "")).startswith("SELFSELECT")]
    picks = next((p["ids"] for p in raw.get("priorities") or [] if p.get("type") == "RARE"), [])
    if not sel or not picks or sel[0] not in mat:
        return None
    name = mat[sel[0]]["name"]
    return {"id": sel[0], "name": name, "per": BOX_PER, "picks": list(picks),
            "pickNames": [mat[i]["name"] for i in picks if i in mat],
            "note": f"箱 N = {name}补进来的数：一箱换任选一种高阶素材 {BOX_PER} 个，只补不够一人份的，人份最低的先补",
            "source": BOX_SOURCE, "rule": BOX_RULE}


def char_need(rule: dict) -> tuple[Counter, int]:
    """Materials and gold for every breakthrough plus every skill level up to 12."""
    c = rule["chars"][0]
    need, gold = Counter(), 0
    for b in c["breakthroughs"]:
        gold += int(b["gold"])
        for m in b["materials"]:
            need[m["resourceId"]] += int(m["count"])
    for s in c["skills"]:
        for lv in s["levels"]:
            if int(lv["targetLevel"]) <= MAX_SKILL_LEVEL:
                gold += int(lv["gold"])
                for m in lv["materials"]:
                    need[m["resourceId"]] += int(m["count"])
    return need, gold


def weapon_need(rule: dict) -> tuple[Counter, int]:
    w = rule["weapons"][0]
    need, gold = Counter(), 0
    for b in w["breakthroughs"]:
        gold += int(b["gold"])
        for m in b["materials"]:
            need[m["resourceId"]] += int(m["count"])
    return need, gold


def char_uses(rule: dict) -> dict[str, Counter]:
    """material id -> {use: count} for the same breakthroughs and skills `char_need` sums."""
    c = rule["chars"][0]
    out: dict[str, Counter] = {}
    for b in c["breakthroughs"]:
        if not b["materials"]:
            continue
        if not str(b.get("nodeId", "")).startswith("charBreak"):
            raise RuntimeError(f"breakthrough node {b.get('nodeId')!r} carries materials; no use name is known for it")
        for m in b["materials"]:
            out.setdefault(m["resourceId"], Counter())[USE_ELITE] += int(m["count"])
    for s in c["skills"]:
        for lv in s["levels"]:
            t = int(lv["targetLevel"])
            if t <= MAX_SKILL_LEVEL:
                for m in lv["materials"]:
                    out.setdefault(m["resourceId"], Counter())[USE_SKILL_UP if t <= SKILL_UP_MAX else USE_SKILL_MASTER] += int(m["count"])
    return out


def weapon_uses(wneed: Counter) -> dict[str, Counter]:
    """Every weapon material (rules or the 武器信息 cards) is a breakthrough material."""
    return {mid: Counter({USE_WEAPON_BREAK: n}) for mid, n in wneed.items()}


def trim_wiki_origin(d: dict) -> dict:
    """A wiki entry cut down to its 物品来源 chapter: one string per block, in order."""
    doc = (d.get("item") or {}).get("document") or {}
    dm, wc = doc.get("documentMap") or {}, doc.get("widgetCommonMap") or {}

    def text(o) -> str:
        if isinstance(o, dict):
            return (o["text"] if isinstance(o.get("text"), str) else "") + "".join(
                text(v) for k, v in o.items() if not (k == "text" and isinstance(v, str)))
        if isinstance(o, list):
            return "".join(text(v) for v in o)
        return ""
    lines = []
    for ch in doc.get("chapterGroup") or []:
        if ch.get("title") != ORIGIN_CHAPTER:
            continue
        for w in ch.get("widgets") or []:
            for tab in ((wc.get(w.get("id")) or {}).get("tabDataMap") or {}).values():
                c = dm.get((tab or {}).get("content")) or {}
                bm = c.get("blockMap") or {}
                for bid in c.get("blockIds") or list(bm):
                    t = text(bm.get(bid)).strip()
                    if t:
                        lines.append(t)
    return {"itemId": (d.get("item") or {}).get("itemId"), "name": (d.get("item") or {}).get("name"), "lines": lines}


def material_origin(src: RulesSource, name: str, wiki_ids: dict[str, str]) -> dict | None:
    """The material's 物品来源 lines sorted into 采集 / 理智关卡 / 其它; None when the wiki has
    no entry or the entry has no 物品来源 lines (the caller lists those, nothing is guessed)."""
    wid = wiki_ids.get(name)
    if not wid:
        return None
    lines = src.get(f"wiki-origin-{wid}", "/web/v1/wiki/item/info", f"id={wid}", trim_wiki_origin)["lines"]
    if not lines:
        return None
    by = {"采集": [l for l in lines if "采集" in l]}
    by["理智关卡"] = [l for l in lines if "协议空间" in l and l not in by["采集"]]
    by["其它"] = [l for l in lines if l not in by["采集"] and l not in by["理智关卡"]]
    kind = ORIGIN_GATHER if by["采集"] else ORIGIN_STAGE if by["理智关卡"] else ORIGIN_OTHER
    return {"kind": kind, **by, "wikiItemId": wid}


def folded_origin(parts: list[dict]) -> dict | None:
    """An exp row's origin: the union of the origins of the cards folded into it, each
    line once, in the order of `parts`; kind by material_origin's rule (first present).
    None when none of the cards has an origin."""
    got = [r for r in parts if r.get("origin")]
    if not got:
        return None
    by = {k: list(dict.fromkeys(l for r in got for l in r["origin"][k])) for k in ("采集", "理智关卡", "其它")}
    kind = ORIGIN_GATHER if by["采集"] else ORIGIN_STAGE if by["理智关卡"] else ORIGIN_OTHER
    return {"kind": kind, **by, "wikiItemId": None,
            "from": [r["name"] for r in got], "wikiItemIds": [r["origin"]["wikiItemId"] for r in got]}


def folded_cards(rows: list[dict], sid: str) -> tuple[list[dict], str, str]:
    """The exp cards folded into `sid`, highest rarity first; the icon an exp row borrows
    (the first of them that has one) and the note's words naming it ("" when none has)."""
    parts = sorted((r for r in rows if r.get("sumInto") == sid), key=lambda r: (-(r["rarity"] or 0), r["name"]))
    top = next((r for r in parts if r["icon"]), None)
    return parts, top["icon"] if top else "", f"；图标借{top['name']}" if top else ""


def level_totals(rows: list[dict]) -> tuple[int, int]:
    """Gold and exp for 1 -> 90. Negative entries are the level-90 sentinel, skipped."""
    return (sum(int(r["gold"]) for r in rows if int(r["gold"]) >= 0),
            sum(int(r["exp"]) for r in rows if int(r["exp"]) >= 0))


def parse_online_date(s: str) -> str:
    m = _DATE.search(s or "")
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""


def wiki_entries(src: RulesSource, subtype: str, rarity: str) -> list[dict]:
    """Every catalog entry of `subtype` (干员 / 武器) at `rarity`, with its wiki
    attributes: name, wikiItemId, onlineDate, obtain, kind (类型), dotType."""
    cat = src.get("wiki-catalog", "/web/v1/wiki/item/catalog", "typeMainId=1&onlyOnline=true", trim_catalog)
    items = [it for it in _catalog_items(cat, subtype)
             if any(x.get("subTypeId") == "10000" and x.get("value") == RARITY_TAG[rarity]
                    for x in it["brief"].get("subTypeList", []))]
    wtags = _weapon_tags(cat, subtype)
    rows = []
    for it in items:
        info = src.get(f"wiki-item-{it['itemId']}", "/web/v1/wiki/item/info", f"id={it['itemId']}", trim_wiki_item)
        item = info.get("item") or {}
        attrs = item.get("attrs") or wiki_attrs(item)
        rows.append({"name": it["name"], "wikiItemId": str(it["itemId"]),
                     "onlineDate": parse_online_date(attrs.get("上线时间", "")), "onlineText": attrs.get("上线时间", ""),
                     "obtain": attrs.get("主要获取方式", ""), "kind": attrs.get("类型", ""),
                     "dotType": it["brief"].get("dotType") or "", "publishedAtTs": int(it.get("publishedAtTs") or 0),
                     "weaponType": next((wtags[x["value"]] for x in it["brief"].get("subTypeList", [])
                                         if x.get("subTypeId") == WEAPON_TAG_GROUP and x.get("value") in wtags), "")})
    return rows


def wiki_item_names(src: RulesSource) -> dict[str, str]:
    """Every catalog entry's id -> name (the material cards point at 物品 ids)."""
    cat = src.get("wiki-catalog", "/web/v1/wiki/item/catalog", "typeMainId=1&onlyOnline=true", trim_catalog)
    return {str(it["itemId"]): it["name"] for sub in cat["catalog"][0]["typeSub"] for it in sub["items"]}


def wiki_material_ids(src: RulesSource) -> dict[str, str]:
    """name -> wiki item id for the 物品 and 贵重品库 listings (where every calculator material has its entry)."""
    cat = src.get("wiki-catalog", "/web/v1/wiki/item/catalog", "typeMainId=1&onlyOnline=true", trim_catalog)
    return {it["name"]: str(it["itemId"]) for sub in cat["catalog"][0]["typeSub"] if sub["name"] in ("物品", "贵重品库")
            for it in sub["items"]}


def newest(entries: list[dict]) -> tuple[dict, list[dict]]:
    """(the entry with the latest 上线时间 - future dates count -, all sorted newest-first)."""
    dated = sorted((e for e in entries if e["onlineDate"]),
                   key=lambda r: (r["onlineDate"], r["publishedAtTs"], r["name"]), reverse=True)
    if not dated:
        raise RuntimeError("no entry with an 上线时间")
    return dated[0], dated


def signature_weapon(weapons: list[dict], op: dict, weapon_type: str) -> dict | None:
    """The weapon sold in 限时特卖 on the operator's release day, of her weapon type;
    None unless exactly one."""
    hits = [w for w in weapons
            if w["onlineDate"] == op["onlineDate"] and w["kind"] == weapon_type and w["obtain"] == SIGNATURE_OBTAIN]
    return hits[0] if len(hits) == 1 else None


def material_cards(doc: dict, chapter: str, widgets: tuple[str, ...], names: dict[str, str]) -> Counter:
    """{material name: count} summed over the `entry` cards of the documents behind
    the named widgets of the named chapter; empty when the entry has no such cards."""
    d = (doc.get("item") or {}).get("document") or {}
    wcm = d.get("widgetCommonMap") or {}
    dm = d.get("documentMap") or {}
    out: Counter = Counter()
    for grp in d.get("chapterGroup") or []:
        if grp.get("title") != chapter:
            continue
        for w in grp.get("widgets") or []:
            if w.get("title") not in widgets:
                continue
            for tab in ((wcm.get(w["id"]) or {}).get("tabDataMap") or {}).values():
                docid = tab.get("content") if isinstance(tab, dict) else None
                for card in (dm.get(docid) or {}).get("cards") or []:
                    out[names.get(card["id"], f"?{card['id']}")] += int(card["count"])
    return out


def foresight_entry(fs: dict, rarity: str, calc_ids: set[str], wtype: str, who: str) -> dict:
    """Her entry of the preview table (see WEAPON_KIND): of `rarity`, not listed by the
    calculator, then of her weapon type when more than one is left. Anything but exactly
    one raises: a guess would put someone else's numbers on the page."""
    cands = [e for e in fs.values() if str(e.get("rarity")) == rarity
             and hashlib.md5(str(e.get("charId", "")).encode("utf-8")).hexdigest() not in calc_ids]
    if len(cands) > 1 and wtype:
        cands = [e for e in cands if wtype in {WEAPON_KIND.get(w.split("_")[1] if w.count("_") >= 2 else "", "")
                                               for w in e.get("weaponIds") or []}]
    if len(cands) != 1:
        codes = "、".join(str(e.get("charId")) for e in cands) or "无"
        exc = RuntimeError(f"{who}: not in the calculator, no material cards in the wiki entry, and the preview "
                           f"table has {len(cands)} unlisted {rarity}-star entries of weapon type {wtype or '?'} "
                           f"({codes}) - cannot pick hers")
        if not cands:
            exc.unpublished = True
        raise exc
    return cands[0]


def foresight_names(entry: dict, maaend: dict[str, str], mat: dict[str, dict]) -> dict[str, str]:
    """Item code -> name for the codes of `entry`: the calculator's material-list first
    (its ids are md5 of the code - item_char_skill_specialize_6 -> 跃迁浆体涂片, which
    MaaEnd's strings did not have on 2026-10-14), MaaEnd's `iconRecognition.name.*` else
    (折金票 = item_gold is not a calculator material)."""
    out = dict(maaend)
    for st in (entry.get("stageMaterials") or {}).values():
        for key, codes in st.items():
            if key.endswith("Ids"):
                for code in codes:
                    m = mat.get(hashlib.md5(str(code).encode("utf-8")).hexdigest())
                    if m and m.get("name"):
                        out[code] = m["name"]
    return out


def foresight_need(entry: dict, item_names: dict[str, str]) -> tuple[Counter, int]:
    """{material name: count} and gold from the preview table's highest stage."""
    stages = entry["stageMaterials"]
    st = stages[str(max(int(k) for k in stages))]
    need, gold = Counter(), 0
    for key in FORESIGHT_LISTS:
        for iid, cnt in zip(st.get(key + "Ids", []), st.get(key + "Cnt", []), strict=True):
            nm = item_names.get(iid)
            if not nm:
                raise RuntimeError(f"preview-table item id without a name: {iid}")
            need[nm] += int(cnt)
    for key in ("skGold", "upGold"):
        for iid, cnt in zip(st.get(key + "Ids", []), st.get(key + "Cnt", []), strict=True):
            if item_names.get(iid) == "折金票":
                gold += int(cnt)
    return need, gold


def by_name_to_ids(counts: Counter, mat: dict[str, dict]) -> Counter:
    ids = {m["name"]: mid for mid, m in mat.items()}
    out: Counter = Counter()
    for nm, c in counts.items():
        if nm == "折金票":
            continue
        if nm not in ids:
            raise RuntimeError(f"material named in the source but not in material-list: {nm}")
        out[ids[nm]] += c
    return out


def _is_released(entry: dict, today: str) -> bool:
    """True once release day is here and the official wiki no longer marks her as preview.

    Endfield banners open at 12:00 UTC+8 on release day; before noon (or past midnight
    when the wiki has not cleared the preview tag yet) the entry keeps
    `dotType == "label_type_preview"` while holding back calculator / material-card
    data (#197, 2026-11-25 小刻)."""
    d = entry.get("onlineDate") or ""
    if not d or d > today:
        return False
    return entry.get("dotType") != "label_type_preview"


def pick_standards(ranked: list[dict], today: str, rarity: str, char_name: str = "") -> list[tuple[str, str, str, str]]:
    """(who, role, label, chosenBy) of each standard, in order (the docstring's Standards
    section): the newest released entry, then the announced one with the nearest date."""
    star = STAR[rarity]
    if char_name:
        return [(char_name, "named", "指定干员", "--char")]
    released = [e for e in ranked if _is_released(e, today)]
    upcoming = [e for e in ranked if not _is_released(e, today)]
    picks = []
    if released:
        picks.append((released[0]["name"], "current", f"最新{star}星", f"百科上线时间最新、已上线的{star}星"))
    if upcoming:
        picks.append((upcoming[-1]["name"], "next", f"下一位{star}星", f"百科里已公布、上线日期最近的未上线{star}星"))
    return picks


def _fallback_current(src: RulesSource, ctx: dict, ops: list[dict], released: list[dict],
                      role: str, label: str, chosen_by: str, weapon_name: str,
                      first_who: str, first_exc: Exception) -> tuple[dict, str]:
    """Walk older released operators when the newest one has no data yet (unpublished=True)."""
    errs = [f"{first_who}：{type(first_exc).__name__}: {first_exc}"]
    for cand in released[1:]:
        fb = cand["name"]
        try:
            return build_standard(src, ctx, ops, fb, role, label, chosen_by, weapon_name), "；".join(errs)
        except Exception as exc:
            if not getattr(exc, "unpublished", False):
                raise
            errs.append(f"{fb}：{type(exc).__name__}: {exc}")
    raise first_exc


def build(src: RulesSource, pulled_at: str, today: str, char_name: str = "", weapon_name: str = "",
          rarity: str = "6") -> dict:
    raw_mat = src.get("material-list", "/web/v1/game/endfield/calculate/material-list")
    mat = material_table(raw_mat)
    box = self_select_box(raw_mat, mat)
    listed = src.get("search-chars", "/web/v1/game/endfield/search-chars", "", trim_search_chars)["chars"]
    weapons_listed = src.get("search-weapons", "/web/v1/game/endfield/search-weapons", "", trim_search_weapons)["weapons"]
    ctx = {"mat": mat, "calc_ids": {c["name"]: c["id"] for c in listed},
           "weapon_types": {c["name"]: str(((c.get("weaponType") or {}).get("value")) or "") for c in listed},
           "weapons_listed": weapons_listed, "wid_of": {w["name"]: w["id"] for w in weapons_listed},
           "wnames": wiki_item_names(src), "today": today, "rarity": rarity}

    # 1. who - from the official wiki: the current standard and the announced next one
    ops = wiki_entries(src, "干员", rarity)
    _top, ranked = newest(ops)
    released = [e for e in ranked if _is_released(e, today)]
    picks = pick_standards(ranked, today, rarity, char_name)
    if not picks:
        raise RuntimeError("no entry to build a standard for")
    standards, next_error = [], ""
    for i, (who, role, label, chosen_by) in enumerate(picks):
        try:
            standards.append(build_standard(src, ctx, ops, who, role, label, chosen_by, weapon_name if i == 0 else ""))
        except Exception as exc:  # the next one is optional; current falls back only when unpublished
            if i == 0:
                if not char_name and role == "current" and getattr(exc, "unpublished", False) and len(released) >= 2:
                    std, next_error = _fallback_current(src, ctx, ops, released, role, label, chosen_by,
                                                        weapon_name, who, exc)
                    standards.append(std)
                    continue
                raise
            if not next_error:
                next_error = f"{who}：{type(exc).__name__}: {exc}"
                log.debug("需求表：下一位干员 %s 构建失败（%s: %s）", who, type(exc).__name__, exc)
                log.warning("需求表：下一位干员 %s 核算失败，主表照常产出", who, exc_info=True)
    first = standards[0]
    nxt = next((s for s in standards[1:] if s["role"] == "next"), None)
    return {
        "built": pulled_at,
        "games": [{
            "game": GAME, "gameId": GAME_ID, "caliber": first["caliber"], "footnote": first["footnote"], "source": SOURCE,
            "sections": list(SECTIONS), "groups": first["groups"], "useSource": first["useSource"],
            "originSource": ORIGIN_SOURCE, "originMissing": first["originMissing"],
            "lagMinutes": LAG_MINUTES, "lagNote": LAG_NOTE, "box": box,
            "standard": first["charId"] or first["wikiItemId"], "standards": standards, "rows": first["rows"],
            "coverage": {
                "operator": first["name"], "releasedAt": first["releasedAt"], "status": first["status"],
                "weapon": first["weapon"]["name"], "weaponStatus": first["weapon"]["status"], "asOf": today,
                "sources": first["sources"],
                "candidates": [f"{r['name']} {r['onlineDate']}{'（未实装）' if not _is_released(r, today) else ''}" for r in ranked],
                "next": ({"name": nxt["name"], "releasedAt": nxt["releasedAt"], "status": nxt["status"],
                          "weapon": nxt["weapon"]["name"]} if nxt else None),
                "nextError": next_error,
            },
        }],
    }


def build_standard(src: RulesSource, ctx: dict, ops: list[dict], who: str, role: str, label: str, chosen_by: str,
                   weapon_name: str = "") -> dict:
    """One entry of `standards[]`: her (and her signature weapon's) numbers, rows and essence advice."""
    mat, calc_ids, weapon_types = ctx["mat"], ctx["calc_ids"], ctx["weapon_types"]
    weapons_listed, wid_of, wnames = ctx["weapons_listed"], ctx["wid_of"], ctx["wnames"]
    today, rarity = ctx["today"], ctx["rarity"]
    op = next((e for e in ops if e["name"] == who), None) or {"name": who, "wikiItemId": "", "onlineDate": "", "obtain": "", "dotType": ""}
    status = "已实装" if _is_released(op, today) else "未实装"
    # The calculator's weaponType once she is listed, else her wiki entry's weapon tag.
    wtype = weapon_types.get(who, "") or op.get("weaponType", "")
    weapon: dict | None
    if weapon_name:
        weapon, weapon_reason = {"name": weapon_name, "wikiItemId": "", "onlineDate": "", "obtain": "", "kind": ""}, "--weapon"
    else:
        weapon = signature_weapon(wiki_entries(src, "武器", rarity), op, wtype)
        if weapon:
            weapon_reason = f"百科：与 {who} 同日（{op['onlineDate']}）上线、同为{wtype}、主要获取方式「{SIGNATURE_OBTAIN}」的唯一一把"
        elif not wtype:
            weapon_reason = f"计算器还没收录 {who}，拿不到她的武器类型；百科词条也不写类型，专武等她收录后再定"
        else:
            weapon_reason = f"百科里没有与 {who} 同日上线、同为{wtype}、「{SIGNATURE_OBTAIN}」的六星武器"

    # 2. her numbers: calculator -> wiki cards -> client preview table
    sources = {}
    cuses: dict[str, Counter] | None = None
    need_by_id: Counter
    op_gold: int
    need_note = {}
    lv = None
    if who in calc_ids:
        rule = src.get(f"rules-char-{calc_ids[who]}", "/web/v1/game/endfield/calculate/rules", f"charIds={calc_ids[who]}", trim_rules)
        need_by_id, op_gold = char_need(rule)
        cuses = char_uses(rule)
        lv = rule
        sources["need"] = SRC_CALC
    else:
        cards = Counter()
        if op.get("wikiItemId"):
            doc = src.get(f"wiki-doc-{op['wikiItemId']}", "/web/v1/wiki/item/info", f"id={op['wikiItemId']}", trim_wiki_doc)
            cards = material_cards(doc, OP_CHAPTER, OP_WIDGETS, wnames)
        if cards:
            need_by_id, op_gold = by_name_to_ids(cards, mat), cards.get("折金票", 0)
            sources["need"] = SRC_WIKI
        else:
            fs = src.get_url("client-foresight", FORESIGHT_URL, trim_foresight)
            names = src.get_url("client-item-names", ITEM_NAMES_URL, trim_item_names)
            entry = foresight_entry(fs, rarity, set(calc_ids.values()), wtype, who)
            by_name, op_gold = foresight_need(entry, foresight_names(entry, names, mat))
            need_by_id = by_name_to_ids(by_name, mat)
            sources["need"] = SRC_FORESIGHT
            sources["foresightCharId"] = entry.get("charId", "")
            need_note = {nm: "预览表的数含天赋树" for nm in FORESIGHT_WITH_TALENTS}

    # 3. the weapon's numbers: calculator -> wiki cards -> 待定
    wneed: Counter = Counter()
    w_gold = 0
    weapon_status = "待定"
    if weapon and weapon["name"] in wid_of:
        wrule = src.get(f"rules-weapon-{wid_of[weapon['name']]}", "/web/v1/game/endfield/calculate/rules",
                        f"weaponIds={wid_of[weapon['name']]}", trim_rules)
        wneed, w_gold = weapon_need(wrule)
        lv = lv or wrule
        sources["weapon"], weapon_status = SRC_CALC, "已收录"
    elif weapon and weapon.get("wikiItemId"):
        doc = src.get(f"wiki-doc-{weapon['wikiItemId']}", "/web/v1/wiki/item/info", f"id={weapon['wikiItemId']}", trim_wiki_doc)
        cards = material_cards(doc, WP_CHAPTER, WP_WIDGETS, wnames)
        if cards:
            wneed, w_gold = by_name_to_ids(cards, mat), cards.get("折金票", 0)
            sources["weapon"], weapon_status = SRC_WIKI, "百科卡片"
    if weapon_status == "待定":
        sources["weapon"] = "待定：" + (f"{weapon['name']} 既不在计算器里也没有百科材料卡片" if weapon else weapon_reason)
    if lv is None:
        # Level-up gold / exp are the same table in every rules response; take them
        # from the first listed weapon when neither hers nor her weapon's is available.
        first = weapons_listed[0]
        lv = src.get(f"rules-weapon-{first['id']}", "/web/v1/game/endfield/calculate/rules", f"weaponIds={first['id']}", trim_rules)
        sources["levels"] = f"{SRC_CALC}（等级表取自 {first['name']} 的应答，各角色相同）"
    else:
        sources["levels"] = SRC_CALC
    char_gold, char_exp = level_totals(lv["charLevelRules"])
    weap_gold, weap_exp = level_totals(lv["weaponLevelRules"])
    gold_total = op_gold + char_gold + w_gold + weap_gold
    who_group, weapon_group = OWNER_CHAR, OWNER_WEAPON
    wuses = weapon_uses(wneed)
    wiki_ids = wiki_material_ids(src)
    origin_missing = []

    def by_use(mid: str) -> tuple[list[dict], str | None]:
        """`uses` and the use-section of one material; group None when the operator's
        numbers did not come from the calculator (no per-step split to read)."""
        if cuses is None and need_by_id.get(mid):
            return [], None
        u = cuses.get(mid, Counter()) + wuses.get(mid, Counter()) if cuses is not None else wuses.get(mid, Counter())
        uses = [{"use": k, "need": u[k]} for k in USE_ORDER if u.get(k)]
        return uses, (uses[0]["use"] if len(uses) == 1 else USE_SHARED if uses else None)

    # 4. rows: every material, with this build's need (0 when the build does not use it)
    rows = []
    for mid, m in mat.items():
        nm = m["name"]
        row = {"id": mid, "name": nm, "rarity": m["rarity"], "icon": m["icon"], "need": 0, "group": None,
               "section": section_of(nm, m["kind"]),
               "stage": STAGE.get(nm) or (GATHER if nm in GATHERED else None), "note": need_note.get(nm)}
        c, w = need_by_id.get(mid, 0), wneed.get(mid, 0)
        row["origin"] = material_origin(src, nm, wiki_ids)
        if row["origin"] is None:
            origin_missing.append(nm)
        row["owner"] = "干员 + 专武" if c and w else "干员" if c else "专武" if w else None
        uses, use_group = by_use(mid)
        row["uses"] = uses
        if m["kind"] != "materials":
            row.update(need=None, exp=m["exp"], sumInto=EXP_CHAR if m["kind"] == "charExpMaterials" else EXP_WEAPON,
                       stage="干员经验" if m["kind"] == "charExpMaterials" else "武器经验")
        elif nm == "折金票":
            row.update(need=gold_total, group=USE_SHARED, owner="干员 + 专武",
                       note=("；".join(x for x in (row["note"], f"干员 {op_gold + char_gold:,} + 专武 {w_gold + weap_gold:,}") if x)))
        elif c and w:
            row.update(need=c + w, group=use_group or USE_SHARED, note=f"干员 {c} + 专武 {w}")
        elif c:
            row.update(need=c, group=use_group or who_group)
        elif w:
            row.update(need=w, group=use_group or weapon_group)
        elif nm == "高阶培养自选箱Ⅰ":
            row.update(need=None, note=f"一箱换任选一种高阶素材 {BOX_PER} 个；页面拿它补不够一人份的高阶素材（games[].box）")
        else:
            row["note"] = f"{who} 的满练不用它"
        rows.append(row)
    # The two exp rows have no wiki entry of their own: origin is the union of the folded
    # cards' origins, the icon is the highest-rarity card's (the note names it).
    cparts, cicon, cnote = folded_cards(rows, EXP_CHAR)
    wparts, wicon, wnote = folded_cards(rows, EXP_WEAPON)
    rows.append({"id": EXP_CHAR, "name": "干员经验", "rarity": None, "icon": cicon, "need": char_exp,
                 "group": USE_CHAR_LV if cuses is not None else who_group, "owner": "干员",
                 "uses": [{"use": USE_CHAR_LV, "need": char_exp}], "origin": folded_origin(cparts),
                 "section": "经验与货币", "stage": "干员经验", "virtual": True, "note": "五种作战记录 / 认知载体按经验值折算" + cnote})
    rows.append({"id": EXP_WEAPON, "name": "武器经验", "rarity": None, "icon": wicon, "need": weap_exp,
                 "group": USE_WEAPON_LV if cuses is not None else weapon_group, "owner": "专武",
                 "uses": [{"use": USE_WEAPON_LV, "need": weap_exp}], "origin": folded_origin(wparts),
                 "section": "经验与货币", "stage": "武器经验", "virtual": True, "note": "武器检查套组 / 装置 / 单元按经验值折算" + wnote})
    # Rows in section order (the page takes sections in first-seen order): the use
    # sections, then any per-owner fallback groups, then rows with no group.
    order = {g: i for i, g in enumerate(USE_ORDER[:-1] + (who_group, weapon_group, USE_SHARED))}
    rows.sort(key=lambda r: (order.get(r["group"], len(order)), 2 if r["need"] is None else 1 if r["need"] == 0 else 0,
                             -(r["need"] or 0), r["name"]))
    groups = list(dict.fromkeys(r["group"] for r in rows if r["group"]))

    online = f"（{op['onlineDate']} 上线）" if op.get("onlineDate") else ""
    wlabel = f"专武 {weapon['name']}" if weapon else "专武待定"
    caliber = f"{label} {who}{online}：1→90 全突破、四技能 12、{wlabel} 1→90；不含天赋"
    footnote = (f"人份 = 库存 ÷ {who}满练所需（1→90 全突破、四技能 12、{wlabel} 1→90，不含天赋"
                + (f"；{op['onlineDate']} 上线的{label}" if op.get("onlineDate") and role != "named" else "") + "）")
    if sources["need"] == SRC_FORESIGHT:
        footnote += "（上线前按客户端预览表，棱柱和折金票含天赋树）"
    weapon_out = ({"id": wid_of.get(weapon["name"], ""), "name": weapon["name"], "releasedAt": weapon.get("onlineDate", ""),
                   "kind": weapon.get("kind", ""), "obtain": weapon.get("obtain", ""), "wikiItemId": weapon.get("wikiItemId", ""),
                   "status": weapon_status, "reason": weapon_reason} if weapon else
                  {"id": "", "name": "", "status": "待定", "reason": weapon_reason})
    if weapon:
        weapon_out["essence"] = essence_advice(src, weapon["name"])
    return {
        "charId": calc_ids.get(who, ""), "name": who, "rarity": int(rarity), "releasedAt": op.get("onlineDate", ""),
        "status": status, "wikiItemId": op.get("wikiItemId", ""), "obtain": op.get("obtain", ""), "dotType": op.get("dotType", ""),
        "role": role, "label": label, "chosenBy": chosen_by, "weapon": weapon_out,
        "sources": sources, "caliber": caliber, "footnote": footnote,
        "groups": groups, "useSource": USE_SOURCE if cuses is not None else "", "originMissing": origin_missing,
        "rows": rows,
    }


def make(src: RulesSource, *, today: str = "", char_name: str = "", weapon_name: str = "",
         rarity: str = "6") -> dict:
    """One table from `src`: live, its `built` and server date are now; offline, the
    saved directory's pulled-at.txt gives both (so a rebuild from fixtures says when
    they were pulled), and saving fixtures writes it."""
    stamp = datetime.now(SERVER_TZ).strftime(BUILT_FORMAT)
    now_today = datetime.now(SERVER_TZ).strftime("%Y-%m-%d")
    if src.offline is not None:
        meta = src.offline / "pulled-at.txt"
        if meta.exists():
            stamp, _, saved_today = meta.read_text(encoding="utf-8").strip().partition("\t")
            now_today = saved_today or now_today
    today = today or now_today
    if src.offline is None and src.save is not None:
        src.save.mkdir(parents=True, exist_ok=True)
        (src.save / "pulled-at.txt").write_text(f"{stamp}\t{today}\n", encoding="utf-8")
    return build(src, stamp, today, char_name, weapon_name, rarity)


def summary(table: dict) -> str:
    """One line on what a table holds (the wrapper prints it, the relay logs it)."""
    g = table["games"][0]

    def one(st: dict) -> str:
        ess = st["weapon"].get("essence") or {}
        essence = ("，基质 " + "/".join(t["name"] for t in ess["terms"]) + f" 在 {len(ess['points'] or [])} 处"
                   if ess.get("terms") else f"，基质建议缺：{ess['reason']}" if ess else "")
        return (f"{st['name']}（{st['releasedAt'] or '?'} 上线，{st['status']}）+ {st['weapon']['name'] or '专武待定'}"
                f"（{st['weapon']['status']}），用量来自 {st['sources']['need']}{essence}")
    nxt = "；下一位 " + one(g["standards"][1]) if len(g["standards"]) > 1 else ""
    err = f"；下一位没建成：{g['coverage']['nextError']}" if (g.get("coverage") or {}).get("nextError") else ""
    return f"{one(g['standards'][0])}{nxt}{err}，{len(g['rows'])} rows，built {table['built']}"


log = logging.getLogger("ark.needtable")

MARK = "needtable.json"
BUILDS_A_DAY = 2
SECOND_TRY_AFTER = timedelta(minutes=30)
_lock = threading.Lock()
# This process's builds: the thread, and the server day, count and end of the builds
# started on it - so the cap holds even when the mark file cannot be written.
_running: dict = {}


def need_key(topic: str) -> str:
    """`state/<same hash as the state>.need.json`; built from state_key so the names cannot drift apart."""
    return state_key(topic)[:-len(".json")] + ".need.json"


def _read_mark(state_dir) -> dict:
    if not state_dir:
        return {}
    m, _corrupt = read_json_loud(Path(state_dir) / MARK, what="材料需求表今日标记", logger=log, expect_type=dict)
    return m if isinstance(m, dict) else {}


def _num(m: dict, key: str) -> int:
    try:
        return int(m.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def due(state_dir, today: str, now: "datetime | None" = None) -> bool:
    """True when a build should start: none yet today, or one failed build that is at
    least SECOND_TRY_AFTER old. Not after a table, a skip (no topic / COS / token), or
    BUILDS_A_DAY builds."""
    m = _read_mark(state_dir)
    if m.get("day") != today:
        return True
    if m.get("ok") or m.get("skip") or _num(m, "tries") >= BUILDS_A_DAY:
        return False
    try:
        return (now or datetime.now(SERVER_TZ)) - datetime.fromisoformat(m.get("last_at") or "") >= SECOND_TRY_AFTER
    except (TypeError, ValueError):   # unreadable, or a time without its zone: the cap still holds
        return True


def _mark(state_dir, mark: dict) -> None:
    try:
        atomic_write_text(state_dir / MARK, json.dumps(mark, ensure_ascii=False))
    except OSError:
        log.warning("需求表的当天记号写不进去；这台机器今天照样最多建 %d 次", BUILDS_A_DAY, exc_info=True)


def _settle(cfg, today: str, at: datetime, ok: bool, what: str, *, skip=False, exc=None) -> None:
    """Record how today's build ended and route it (the module docstring's list)."""
    prev = _read_mark(cfg.state_dir)
    same = prev.get("day") == today
    tries = (_num(prev, "tries") if same else 0) + (0 if skip else 1)
    # Server days before today that ended without a table, since the last one with it.
    missed = _num(prev, "missed_days")
    if not same and prev.get("day") and not prev.get("ok") and not prev.get("skip") and _num(prev, "tries"):
        missed += 1
    # Failed builds since the last table, and since the last group message about them.
    in_row = _num(prev, "fails_in_row")
    unpushed = _num(prev, "unpushed_fails")
    failed_today = prev.get("what", "") if same and not prev.get("ok") and not prev.get("skip") else ""
    last_ok = f"{prev['last_ok_day']} 那天" if prev.get("last_ok_day") else "上次"
    mark = {"day": today, "ok": ok, "skip": skip, "tries": tries, "last_at": at.isoformat(timespec="seconds"),
            "what": what, "missed_days": missed, "fails_in_row": in_row,
            "unpushed_fails": unpushed,
            "last_ok_day": prev.get("last_ok_day", "")}
    if skip:
        log.info("%s，需求表不重建", what)
    elif ok:
        log.info("需求表已重算并放上 COS：%s", what)
        if missed or failed_today:
            before = [f"之前连着 {missed} 天没算成，App 库存页那几天用的是{last_ok}的表"] if missed else []
            if failed_today:
                before.append(f"今天第 1 次没算成（{failed_today}），过了半小时重试成了")
            # 重试/次日恢复成功属于事后闭环与瞬态重试成功：记 info（不进日报、不刷群）；
            # 连败达到上限时下方仍打 warning 直推企微群。
            log.info("终末地「最新六星满练要多少」表今天重算成了；%s", "；".join(before))
        mark.update(missed_days=0, fails_in_row=0, unpushed_fails=0, last_ok_day=today)
    else:
        later = "过半小时再试一次" if tries < BUILDS_A_DAY else "明天再试"
        in_row += 1
        techlog.add_red(today, "需求表没重算成", [f"终末地需求表今天第 {tries} 次没重算成：{what}"],
                        state_dir=cfg.state_dir, now=at)
        # D210：首次失败即打 WARNING 直推群告警，绝不压低到第 2 次才报（早班机器可能当天就关机）。
        log.warning("终末地「最新六星满练要多少」表今天第 %d 次没重算成（连败 %d 次，这次：%s）。App 库存页还用%s的表，%s",
                    tries, in_row, what, last_ok, later)
        if exc is not None:
            log.debug("需求表构建失败堆栈", exc_info=exc)
        mark.update(fails_in_row=in_row, unpushed_fails=0)
    _mark(cfg.state_dir, mark)


def next_moment(state_dir, now: datetime) -> "tuple[datetime, str] | None":
    """When the loop must wake for the same server day's second try (engine.next_deadline):
    SECOND_TRY_AFTER past the failed one, which _settle promised (「过半小时再试一次」). Nothing
    else woke the loop then, so the second try waited for the hour backstop (dispatch
    relay-audit-round2-1108 N-05). While a build runs on its thread its end wakes nothing
    either: the loop looks again SECOND_TRY_AFTER later at the latest. None when no second
    try is due today, or its moment has passed (the tick that comes first starts it)."""
    today = now.strftime("%Y-%m-%d")
    with _lock:
        t = _running.get("thread")
        running_day = _running.get("day")
        running_count = _num(_running, "count")
        ended = _running.get("ended")
    if t is not None and t.is_alive():
        return (now + SECOND_TRY_AFTER, "看终末地需求表重算完没有")
    if running_day == today and running_count >= BUILDS_A_DAY:
        return None
    m = _read_mark(state_dir)
    if m.get("day") != today or m.get("ok") or m.get("skip") or _num(m, "tries") >= BUILDS_A_DAY:
        return None
    try:
        at = datetime.fromisoformat(m.get("last_at") or "") + SECOND_TRY_AFTER
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        return None
    if running_day == today and isinstance(ended, datetime) and ended.tzinfo is not None:
        at = max(at, ended + SECOND_TRY_AFTER)
    return (at, "终末地需求表当天第二次重算") if at > now else None


def _live_table(cfg) -> dict:
    _self_build = _sys.modules[__name__]
    # 传入 maaend_dir 并在实例上挂载 state_dir：基质与译名直读游戏机本机 MaaEnd，
    # 预览表优先读本地缓存（零海外请求），同时兼容仅接收 maaend_dir 的测试桩构造函数。
    src = _self_build.RulesSource(
        None, None, getattr(cfg, "skland_token", "") or "",
        maaend_dir=getattr(cfg, "maaend_dir", None),
    )
    sd = getattr(cfg, "state_dir", None)
    if sd and hasattr(src, "state_dir"):
        src.state_dir = Path(sd)
    return _self_build.make(src)


def refresh(cfg, now: "datetime | None" = None, *, make=None, cos=None, put=cos_put) -> bool:
    """Build today's table and put it on COS. True when it is there. Never raises.
    `make` / `cos` / `put` are the tests' doors (no network)."""
    _self_build = _sys.modules[__name__]
    at = now or datetime.now(SERVER_TZ)
    today = at.strftime("%Y-%m-%d")
    ended = (lambda: now or datetime.now(SERVER_TZ))   # noqa: E731 - when the attempt ended
    topic = (getattr(cfg, "phone_topic", "") or "").strip()
    cos = cos if cos is not None else state_cos(cfg)
    if not topic or cos is None:
        # Same as the state itself (Mailbox): without a topic or COS there is no App to read it.
        _settle(cfg, today, ended(), False, "这台机器没配手机信箱或腾讯云 COS", skip=True)
        return False
    if not (getattr(cfg, "skland_token", "") or "").strip():
        # The build reads the calculator with the machine's Skland token (build.RulesSource).
        _settle(cfg, today, ended(), False, "这台机器没配森空岛令牌（SKLAND_TOKEN）", skip=True)
        return False
    try:
        table = (make or (lambda: _live_table(cfg)))()
        data = json.dumps(table, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        summary = _self_build.summary(table)    # read before the upload: a table it cannot read is a failed build
    except Exception as exc:  # noqa: BLE001 - whatever broke, today's table is not there; _settle logs the traceback
        _settle(cfg, today, ended(), False, str(exc) or type(exc).__name__, exc=exc)
        return False
    why = put(cos, need_key(topic), data, Mailbox.COS_TIMEOUT)
    if why:
        _settle(cfg, today, ended(), False, f"算好了，但放不上腾讯云（{why}）")
        return False
    _settle(cfg, today, ended(), True, summary)
    return True


def _run(cfg, now) -> None:
    try:
        refresh(cfg, now)
    finally:
        ended = now or datetime.now(SERVER_TZ)
        with _lock:
            _running["ended"] = ended


def step(cfg, now: "datetime | None" = None, *, start=None) -> bool:
    """The engine's tick step: start a build on its own thread when one is due and none
    is running, at most BUILDS_A_DAY a server day and SECOND_TRY_AFTER apart whatever
    the mark file says. True when one was started. `start` replaces the thread in tests."""
    at = now or datetime.now(SERVER_TZ)
    today = at.strftime("%Y-%m-%d")
    if not due(cfg.state_dir, today, at):
        return False
    with _lock:
        t = _running.get("thread")
        if t is not None and t.is_alive():
            return False
        if _running.get("day") != today:
            _running.update(day=today, count=0, ended=None)
        ended = _running.get("ended")
        if _running["count"] >= BUILDS_A_DAY or (ended is not None and at - ended < SECOND_TRY_AFTER):
            return False
        _running["count"] += 1
        _running["ended"] = None
        if start is None:
            t = _running["thread"] = threading.Thread(target=_run, args=(cfg, now), name="need-table", daemon=True)
            t.start()
            return True
    start(lambda: _run(cfg, now))
    return True
