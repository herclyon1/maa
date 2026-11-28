"""离线待办文件（queue/config.json）拉取与执行层：腾讯云 COS 命中即止，GitHub/jsDelivr 门默认关闭。

国内游戏机连不上 GitHub，此前每次拉待办都会串行撞完 4 扇 GitHub/jsDelivr 门白白浪费 20 秒超时。
现在改为优先读 COS `relay/queue/config.json`，命中合法 JSON 立刻返回；GitHub 4 门收进显式开关
`ARK_INBOX_GITHUB_FALLBACK=1`（默认关），COS 失败时直接报错而不拖慢流程。
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import quote as _url_quote

from ark_relay.core import texts
from ark_relay.core.config import SERVER_TZ, both_clocks
from ark_relay.features import queues, sanity_plan
from ark_relay.features.commands import apply_command

_log_inbox = logging.getLogger("ark.inbox")


def receipt_failed(lines: "list[str]") -> bool:
    """判断一批待办回执里有没有失败项（失败行统一以 `✗` 开头）。"""
    return any(str(m).startswith("✗") for m in lines)


def label_version(version: int) -> str:
    """把 YYYYMMDDNN 版本号格式化为易读的 `MM-DD vN`，其他整数原样加 v 前缀。"""
    text = str(version)
    if len(text) != 10:
        return f"v{version}"
    try:
        return f"{text[4:6]}-{text[6:8]} v{int(text[8:10])}"
    except ValueError:
        return f"v{version}"


DEFAULT_URL = ("https://raw.githubusercontent.com/herclyon1/maa/main/"
               "queue/config.json")

# scripts/mac/order.sh 同步写入 COS 的相对对象键（位于 selfupdate 的 relay/ 前缀下，避开桶 30 天清理规则）。
COS_INBOX_KEY = "queue/config.json"
COS_DOOR = "cos"
# 显式开关：默认关闭；仅置为 "1" 时才在 COS 失败或未配置时回退查 GitHub/jsDelivr 4 门。
GITHUB_FALLBACK_ENV = "ARK_INBOX_GITHUB_FALLBACK"


def _github_fallback_enabled() -> bool:
    """是否显式开启了 GitHub/jsDelivr 备用门（默认关闭）。"""
    return os.environ.get(GITHUB_FALLBACK_ENV, "").strip() == "1"


def _alternates(url: str) -> list[str]:
    """把 raw.githubusercontent.com 地址展开成 jsDelivr CDN + raw 源站列表（仅在显式开关开启时使用）。"""
    prefix = "https://raw.githubusercontent.com/"
    if not url.startswith(prefix):
        return [url]
    parts = url[len(prefix):].split("/", 3)
    if len(parts) < 4:
        return [url]
    owner, repo, branch, path = parts
    ref = f"gh/{owner}/{repo}@{branch}/{path}"
    return [
        f"https://fastly.jsdelivr.net/{ref}",
        f"https://cdn.jsdelivr.net/{ref}",
        f"https://gcore.jsdelivr.net/{ref}",
        url,
    ]


# 记住最近一次成功应答的门域名，下一轮优先试它。
_last_good = ""
# 线程局部状态：记录本次 `_fetch_cos_once` 是否命中确定性 HTTP 404（对象不存在），用于 `_fetch` 零重试快退。
_cos_probe_state = threading.local()


def _netloc(url: str) -> str:
    """取 http(s) 地址里的主机名部分，地址畸形时安全退回原串不抛异常。"""
    parts = url.split("/")
    return parts[2] if len(parts) > 2 else url


def _fetch(url: str, timeout: int = 20, attempts: int = 3) -> dict | None:
    """拉取待办文件：优先查 COS `relay/queue/config.json`，命中合法 JSON 立刻返回，0 次请求 GitHub/jsDelivr。

    - COS 命中有效 JSON：立刻返回（即使打开了 GitHub 备用开关也不再白跑海外 4 门）；
    - COS 失败且未显式开启 `ARK_INBOX_GITHUB_FALLBACK=1`（默认）：只重试 COS，全失败直接打 WARNING 返回 None；
    - 显式开启 `ARK_INBOX_GITHUB_FALLBACK=1` 时，仅当 COS 失败或未配置才尝试 GitHub/jsDelivr 4 门并取最高版本。
    """
    global _last_good  # noqa: PLW0603 - 进程内记住最近可用的门
    cos = _cos_client()
    use_github = _github_fallback_enabled()
    urls = _alternates(url) if use_github else []
    if urls:
        urls.sort(key=lambda u: _netloc(u) != _last_good)
    doors = ([COS_DOOR] if cos is not None else []) + urls
    if not doors:
        _log_inbox.debug("待办文件未配置腾讯云 COS 且未开启 %s=1，不请求海外备用源", GITHUB_FALLBACK_ENV)
        _log_inbox.warning("待办文件没配腾讯云存储，也未开启海外备用开关，本次不拉取")
        return None
    errors: list[str] = []
    cos_not_found = False
    rounds = 0
    for i in range(attempts):
        rounds = i + 1
        before = errors[:]
        if cos is not None and not cos_not_found:
            _cos_probe_state.not_found = False
            cos_data = _fetch_cos_once(cos, timeout, errors)
            if cos_data is not None:
                _last_good = COS_DOOR
                _log_inbox.debug("待办文件命中腾讯云 COS（v%s），立即返回", cos_data.get("version") or "?")
                _got_on_retry(i, before)
                return cos_data
            if getattr(_cos_probe_state, "not_found", False):
                cos_not_found = True
        if urls:
            best: dict | None = None
            best_ver = -1
            fallback: dict | None = None
            for u in urls:
                data = _fetch_once(u, timeout, errors)
                if data is None:
                    continue
                if fallback is None:
                    fallback = data
                    _last_good = _netloc(u)
                try:
                    ver = int(data.get("version") or 0)
                except (TypeError, ValueError):
                    ver = 0
                if ver > best_ver:
                    best, best_ver = data, ver
                    if ver > 0:
                        _last_good = _netloc(u)
            if best is not None and best_ver > 0:
                _log_inbox.debug("待办文件取自备用门中最新的一份 v%s", best_ver)
                _got_on_retry(i, before)
                return best
            if fallback is not None:
                _got_on_retry(i, before)
                return fallback
        if cos_not_found and not urls:
            # COS 明确返回 404（当前无待办对象）且未开 GitHub 备用门：直接结束，不白等 9 秒重试
            break
        if i + 1 < attempts:
            time.sleep(3 * (i + 1))
    if cos_not_found and not urls:
        _log_inbox.info("待办文件在腾讯云 COS 不存在（HTTP 404），跳过重试")
        return None
    _log_inbox.warning("待办文件一扇门都没取到（试了 %d 扇 × %d 轮）：%s",
                       len(doors), rounds, "；".join(errors[-len(doors):]) or "无详情")
    return None


def _got_on_retry(round_: int, errors: "list[str]") -> None:
    """前几轮没取到、后续重试成功时记一条 INFO 闭环（绝不写进日报）。"""
    if round_:
        _log_inbox.info("待办文件前 %d 轮一扇门都没取到，第 %d 轮取到了\n前几轮：%s", round_, round_ + 1,
                        "；".join(errors) or "无详情")


def _cos_client():
    """复用自更新模块的 COS 客户端；未配齐 COS_* 时返回 None。"""
    from ark_relay.features import selfupdate  # noqa: PLC0415 - selfupdate 绝不反引 inbox
    try:
        return selfupdate._cos()
    except Exception:  # noqa: BLE001 - COS 初始化失败不应抛炸外层
        _log_inbox.debug("待办：COS 客户端建不起来", exc_info=True)
        return None


def _fetch_cos_once(cos, timeout: int = 20,
                    errors: "list[str] | None" = None) -> dict | None:
    """签一次 GET 直接从 COS 读 `relay/queue/config.json`，解析出合法 JSON 字典即返回。"""
    full = f"{cos.prefix}/{COS_INBOX_KEY}"
    url = f"https://{cos.host}/" + _url_quote(full, safe="/")
    try:
        req = urllib.request.Request(url, headers={"Authorization": cos.authorization("GET", full),
                                                   "User-Agent": "ark-relay"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # HTTP 404 表示对象不存在，不是网络瞬态故障，标记后由 _fetch 跳过无意义重试
            _cos_probe_state.not_found = True
        _log_inbox.debug("待办：COS 没答应（%s）", exc)
        if errors is not None:
            errors.append(f"{COS_DOOR}: {exc}")
        return None
    except (urllib.error.URLError, OSError, ValueError,
            http.client.HTTPException) as exc:
        _log_inbox.debug("待办：COS 没答应（%s）", exc)
        if errors is not None:
            errors.append(f"{COS_DOOR}: {exc}")
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        _log_inbox.warning("COS 上的待办文件不是合法 JSON: %s", exc)
        return None
    return data if isinstance(data, dict) else None


def _fetch_once(url: str, timeout: int = 20,
                errors: "list[str] | None" = None) -> dict | None:
    """向单个备用 HTTP 地址拉取待办 JSON（失败仅记 debug，全门失败再由 _fetch 统一打 WARNING）。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ark-relay"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except (urllib.error.URLError, OSError, ValueError,
            http.client.HTTPException) as exc:
        _log_inbox.debug("待办：%s 没答应（%s）", _netloc(url), exc)
        if errors is not None:
            errors.append(f"{_netloc(url)}: {exc}")
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        _log_inbox.warning("待办文件不是合法 JSON: %s", exc)
        return None
    return data if isinstance(data, dict) else None


class Inbox:
    """记住已执行过的最高待办版本号，仅对严格更新的版本执行一次全部指令。"""

    def __init__(self, state_dir: Path, url: str = "", automas_dir: Path | None = None):
        self.url = url or DEFAULT_URL
        self.state_dir = Path(state_dir)
        self.automas_dir = automas_dir
        self.last_fetch_ok = True

    def _store(self):
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        return StateStore(self.state_dir)

    @property
    def applied_version(self) -> int:
        try:
            return int(str(self._store().get("queues", "inbox_version") or 0).strip() or 0)
        except (TypeError, ValueError):
            return 0

    def _remember(self, version: int) -> None:
        self._store().set("queues", "inbox_version", str(version))

    def poll(self) -> tuple[int, list[str]]:
        """拉取一次待办文件并在版本严格更新时应用，返回 `(当前版本号, 回执消息行)`。"""
        have = self.applied_version
        data = self._fetch_or_none()
        self.last_fetch_ok = data is not None
        if data is None:
            return have, []

        try:
            version = int(data.get("version") or 0)
        except (TypeError, ValueError):
            _log_inbox.warning("待办文件的 version 不是整数，忽略")
            return have, []

        if version <= have:
            return have, []

        note = str(data.get("note") or "").strip()
        commands = data.get("commands")
        if not isinstance(commands, list):
            _log_inbox.warning("待办文件 v%s 没有 commands 数组，忽略", version)
            return have, []

        name = str(data.get("name") or "").strip()
        _log_inbox.info("收到待办 v%s（当前 v%s）：%s", version, have, note or "(无说明)")
        try:
            messages = self._apply(commands)
        except Exception as exc:  # noqa: BLE001
            _log_inbox.exception("待办 v%s 应用中途出错", version)
            messages = [f"✗ 应用中途出错：{exc}。出错前的指令已生效，出错后的没有；"
                        "这批指令不会再执行一遍——请核对设置，没生效的指令用新版本重发"]
        self._remember(version)
        head = texts.CONFIG_FAILED if receipt_failed(messages) else texts.INBOX_APPLIED
        title = f"{head}：{name}" if name else head
        body = [f"{both_clocks(datetime.now(tz=SERVER_TZ))} · {label_version(version)}"]
        if note:
            body += ["", note]
        return version, [title, "", *body, "", *messages]

    def _fetch_or_none(self) -> dict | None:
        data = _fetch(self.url)
        if data is None and self.url != DEFAULT_URL:
            _log_inbox.warning("配置的待办地址 %s 一扇门都取不到，改试内置地址 %s", self.url, DEFAULT_URL)
            data = _fetch(DEFAULT_URL)
            if data is not None:
                self.url = DEFAULT_URL
                _log_inbox.warning("内置地址取到了：.env 里的 ARK_INBOX_URL 指着一个已经不存在的文件，请删掉那一行")
        return data

    def _apply(self, commands: list) -> list[str]:
        out: list[str] = []
        others = [c for c in commands if isinstance(c, dict)]
        from ark_relay.features import hardlock  # noqa: PLC0415
        locked = hardlock.active(self.state_dir)

        for cmd in others:
            act = cmd.get("action")
            if locked and act not in hardlock.ORDERS_WHILE_LOCKED:
                out.append("✗ " + hardlock.refused(f"信箱指令「{act}」"))
                continue
            if act == "queue":
                if not self.automas_dir:
                    out.append("✗ 队列：找不到 AUTO-MAS 目录，跳过")
                    continue
                ok, detail = queues.apply(
                    self.automas_dir, str(cmd.get("name") or ""),
                    cmd.get("enabled"), cmd.get("scripts"), state_dir=self.state_dir)
                out.append(("✅ " if ok else "✗ ") + detail)
            elif act == "sanity_plan":
                if not self.automas_dir:
                    out.append("✗ 理智方案：找不到 AUTO-MAS 目录，跳过")
                    continue
                ok, detail = sanity_plan.set_plan(
                    self.automas_dir, str(cmd.get("tab") or ""),
                    str(cmd.get("line") or ""), str(cmd.get("rewards_set") or ""),
                    str(cmd.get("location") or ""))
                out.append(("✅ 理智方案：" if ok else "✗ 理智方案：") + detail)
            else:
                ok, detail = apply_command({**cmd, "confirmed": True})
                out.append(f"✅ {detail}" if ok else f"✗ {act}: {detail}")
        return out
