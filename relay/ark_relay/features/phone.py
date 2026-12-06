"""手机远程控制与状态上报门面：拉起整条手机通道、上报状态、离线待办 `Inbox`，并统一重导出 `phone_parts/` 的 2 个职责子模块，对外保持 100% 接口兼容。

2 个职责子模块（位于 `ark_relay/features/phone_parts/`）：
1. `wire.py`    —— 信封打包/解包（含 `cmd_id` 跨通道去重）、`Quota`、COS 读写与 `cmd/*` 离线补收、
                   配置指令新旧顺序账本 `OrderLedger`、`Heartbeat` 按需心跳与 COS 心跳同步
2. `channel.py` —— `Mailbox`（ntfy 长连接 + 断流/42908 退避 COS 补收）、指令编排与 `StatePusher`、
                   月卡到期登记/提醒、脚本运行时指令排队队列 `CmdQueue`、AUTO-MAS 中文标注与可选项提取
本文件自带 `Inbox` 离线待办（仅走国内腾讯云 COS `relay/queue/config.json`）。
"""
from __future__ import annotations

import contextlib
import http.client
import json
import logging
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import quote as _url_quote

try:
    import win32event
except ImportError:
    win32event = None  # type: ignore[assignment]

from ark_relay.core import texts
from ark_relay.core.config import SERVER_TZ, atomic_write_text, both_clocks
from ark_relay.core.statestore import StateCorruptError
from ark_relay.features import queues, sanity_plan
from ark_relay.features.commands import apply_command
from ark_relay.features.phone_parts import channel as _channel, wire as _wire

log = logging.getLogger("ark.phone")
_log_inbox = logging.getLogger("ark.inbox")


def _start_phone_channel(svc, cfg, engine, notifier, log):
    """拉起整条手机通道：信箱（ntfy + COS cmd/*）、按需心跳、状态防抖推送与两个后台守护线程。"""
    # 主状态写入 COS，ntfy 仅发短通知；同时挂载离线指令只写桶供开机与断流补收
    box = _channel.Mailbox(cfg.phone_topic, cfg.phone_pin, cfg.state_dir, cos=_wire.state_cos(cfg))
    if hasattr(box, "cmd_cos") and box.cmd_cos is None:
        box.cmd_cos = _wire.diag_cos(cfg)
    if hasattr(box, "_defer_cos_delete"):
        box._defer_cos_delete = True
    if hasattr(box, "_defer_claim"):
        box._defer_claim = True
    svc._mailbox = box
    _channel.clear_stop_pushed(cfg.state_dir)

    state_lock = threading.RLock()

    def publish_state(why: str) -> bool:
        if not box.enabled:
            return False
        with state_lock:
            ok, _payload, _why_not = send_state(box, cfg, why, log)
            return ok

    push_state = _channel.StatePusher(publish_state)
    svc._push_state = push_state
    engine._push_state = push_state

    from ark_relay.features import snapshot as _snapshot  # noqa: PLC0415
    hb = _wire.Heartbeat(box.topic, cfg.state_dir, cos=box.cos,
                         live_fn=lambda: _snapshot.live_run_progress(cfg, cfg.state_dir))
    engine._hb = hb
    run_phone_cmd = _channel._make_phone_cmd(engine, notifier, log, hb, push_state, cfg.state_dir,
                                             wake=getattr(svc, "wake", None))
    engine._phone_drain = run_phone_cmd.drain

    import boot_stages  # noqa: PLC0415
    boot_stages.ensure_automas(notifier=notifier)
    started = getattr(getattr(engine, "_started_at", None), "timestamp", lambda: None)()
    backlog_lock = threading.Lock()

    def run_backlog(cmds) -> None:
        with backlog_lock, push_state.held():
            if hasattr(box, "dispatch_backlog"):
                box.dispatch_backlog(cmds, run_phone_cmd, started=started, log=log)
                return
            kept = _channel.boot_backlog(cmds, log, started)
            kept_ids = {id(b) for b in kept}
            for body in cmds:
                done_safe = False
                try:
                    if id(body) in kept_ids:
                        run_phone_cmd(body)
                    done_safe = True
                finally:
                    # 开机补收的 COS 离线指令在确认执行/过滤后立即删除云端对象
                    if done_safe and hasattr(box, "ack_cos_cmd"):
                        box.ack_cos_cmd(body)

    push_state("开机")
    if box.enabled:
        def _stopped() -> bool:
            ev = getattr(svc, "stop_event", None)
            if hasattr(ev, "is_set"):
                return bool(ev.is_set())
            if win32event is not None:
                return (
                    win32event.WaitForSingleObject(ev, 0)
                    == win32event.WAIT_OBJECT_0
                )
            return False

        if hasattr(box, "_boot_async"):
            box._boot_async = True

        def _boot_backlog_worker() -> None:
            try:
                run_backlog(box.fetch())
            except Exception:
                log.exception("开机补收手机离线积压指令没成功，实时通道照常运行")
            finally:
                with backlog_lock:
                    if hasattr(box, "_boot_async"):
                        box._boot_async = False

        # 立刻拉起 ntfy 实时监听和心跳线程，开机积压（ntfy + COS cmd/*）在独立守护线程并行补收，
        # 绝不让开机 COS/ntfy 慢响应阻塞实时长连接线程启动。
        threading.Thread(
            target=lambda: box.listen(
                run_phone_cmd,
                _stopped,
                on_backlog=run_backlog),
            name="phone-mailbox", daemon=True).start()
        threading.Thread(
            target=_boot_backlog_worker,
            name="phone-boot-backlog", daemon=True).start()
        threading.Thread(
            target=lambda: hb.loop(_stopped),
            name="phone-heartbeat", daemon=True).start()

    return push_state


def send_state(box, cfg, why: str, log=log) -> "tuple[bool, dict | None, str]":
    """拼装状态快照并通过 `box` 上报到手机；「停止前」成功送达时原子写入记号防看门服务重复补发。"""
    payload = None
    from ark_relay.features import snapshot  # noqa: PLC0415
    quiet = snapshot.no_process_query() if why in _channel.StatePusher.NEVER_HELD else contextlib.nullcontext()
    box_lock = getattr(box, "_publish_lock", None)
    try:
        with quiet:
            payload = _channel.state_payload(cfg, cfg.state_dir)
        with (box_lock if box_lock is not None else contextlib.nullcontext()):
            ok = box.publish(payload)
            err = getattr(box, "last_error", "") or ""
    except Exception as exc:
        log.warning("状态没能上报到手机（%s）", why, exc_info=True)
        return False, payload, f"{type(exc).__name__}: {exc}"[:160]
    if ok:
        log.info("📱 已上报状态到手机（%s；今天 ntfy 已用 %d 条）", why, box.quota.total())
        try:
            from ark_relay.core import notify  # noqa: PLC0415
            notify.flush_after_network_ok(cfg)
        except Exception:
            log.info("报警直送 Mac 的补交没起来", exc_info=True)
        if why == _channel.STOP_WHY:
            try:
                atomic_write_text(
                    Path(cfg.state_dir) / _channel.STOP_PUSHED_FILE, time.strftime("%Y-%m-%d %H:%M:%S\n"))
            except OSError:
                log.warning("停止前那份送到了，记号没写下，关机时看门服务会再发一次", exc_info=True)
        return True, payload, ""
    log.warning("状态没能上报到手机（%s）：%s；手机上留着上一份状态", why, err or "原因没说")
    return False, payload, err or "原因没说"


# ---------- 离线待办文件（queue/config.json）拉取与执行：仅走国内腾讯云 COS，状态库损坏时 fail-closed 拒执行 ----------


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


# scripts/mac/order.sh 同步写入 COS 的相对对象键（位于 selfupdate 的 relay/ 前缀下，避开桶 30 天清理规则）。
COS_INBOX_KEY = "queue/config.json"
COS_DOOR = "cos"

# 线程局部状态：记录本次 `_fetch_cos_once` 是否命中确定性 HTTP 404（对象不存在），用于 `_fetch` 零重试快退。
_cos_probe_state = threading.local()


def _fetch(url: str = "", timeout: int = 20, attempts: int = 3) -> dict | None:
    """仅从国内腾讯云 COS 拉取 `relay/queue/config.json`；保留 `url` 形参兼容旧签名但绝不请求海外源。"""
    del url
    cos = _cos_client()
    if cos is None:
        from ark_relay.features import errwatch  # noqa: PLC0415
        _log_inbox.warning("待办文件没配腾讯云存储，本次不拉取", extra=errwatch.no_hold())
        return None
    errors: list[str] = []
    cos_not_found = False
    rounds = 0
    for i in range(attempts):
        rounds = i + 1
        before = errors[:]
        _cos_probe_state.not_found = False
        cos_data = _fetch_cos_once(cos, timeout, errors)
        if cos_data is not None:
            _log_inbox.debug("待办文件命中腾讯云 COS（v%s），立即返回", cos_data.get("version") or "?")
            if i:  # 前几轮没取到、后续重试成功：记一条 INFO 闭环（绝不写进日报）
                _log_inbox.info("待办文件前 %d 轮没取到，第 %d 轮取到了\n前几轮：%s", i, i + 1,
                                "；".join(before) or "无详情")
            return cos_data
        if getattr(_cos_probe_state, "not_found", False):
            cos_not_found = True
            # COS 明确返回 404（当前无待办对象）：直接结束，不白等 9 秒重试
            break
        if i + 1 < attempts:
            time.sleep(3 * (i + 1))
    if cos_not_found:
        _log_inbox.info("待办文件在腾讯云 COS 不存在（HTTP 404），跳过重试")
        return None
    from ark_relay.features import errwatch  # noqa: PLC0415
    _log_inbox.warning("待办文件连不上腾讯云存储（试了 %d 轮）\n原因：%s",
                       rounds, "；".join(errors[-3:]) or "无详情",
                       extra=errwatch.no_hold())
    return None


def _cos_client():
    """复用自更新模块的 COS 客户端；未配齐 COS_* 时返回 None，初始化异常记告警。"""
    from ark_relay.features import selfupdate  # noqa: PLC0415 - selfupdate 绝不反引 inbox
    try:
        return selfupdate._cos()
    except Exception:  # noqa: BLE001 - COS 初始化失败不应抛炸外层
        from ark_relay.features import errwatch  # noqa: PLC0415
        _log_inbox.warning("待办文件：腾讯云存储初始化失败，本次跳过拉取", exc_info=True, extra=errwatch.no_hold())
        return None


def _fetch_cos_once(cos, timeout: int = 20,
                    errors: "list[str] | None" = None) -> dict | None:
    """签一次 GET 直接从 COS 读 `relay/queue/config.json`，解析出合法 JSON 字典即返回。"""
    errors = [] if errors is None else errors
    full = f"{cos.prefix}/{COS_INBOX_KEY}"
    url = f"https://{cos.host}/" + _url_quote(full, safe="/")
    try:
        req = urllib.request.Request(url, headers={"Authorization": cos.authorization("GET", full),
                                                   "User-Agent": "ark-relay"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except (urllib.error.URLError, OSError, ValueError,
            http.client.HTTPException) as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
            # HTTP 404 表示对象不存在，不是网络瞬态故障，标记后由 _fetch 跳过无意义重试
            _cos_probe_state.not_found = True
        _log_inbox.debug("待办：COS 没答应（%s）", exc)
        errors.append(f"{COS_DOOR}: {exc}")
        return None
    except Exception as exc:  # noqa: BLE001 - 签名等意外错误回报而不崩溃
        _log_inbox.info("待办文件向腾讯云存储发请求失败", exc_info=True)
        errors.append(f"{COS_DOOR}: {exc}")
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        from ark_relay.features import errwatch  # noqa: PLC0415
        _log_inbox.debug("腾讯云存储上的待办文件内容损坏：%s", exc)
        _log_inbox.warning("腾讯云存储上的待办文件内容损坏，解析不出来", exc_info=True, extra=errwatch.no_hold())
        errors.append(f"{COS_DOOR}: 内容损坏（{exc}）")
        return None
    if not isinstance(data, dict):
        from ark_relay.features import errwatch  # noqa: PLC0415
        _log_inbox.warning("腾讯云存储上的待办文件顶层不是对象，已忽略", extra=errwatch.no_hold())
        errors.append(f"{COS_DOOR}: 顶层不是对象")
        return None
    return data


class Inbox:
    """记住已执行过的最高待办版本号，仅对严格更新的版本执行一次全部指令。"""

    def __init__(self, state_dir: Path, url: str = "", automas_dir: Path | None = None):
        self.url = url
        self.state_dir = Path(state_dir)
        self.automas_dir = automas_dir
        self.last_fetch_ok = True

    def _store(self):
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        return StateStore(self.state_dir)

    def _read_applied_version(self) -> int:
        raw = self._store().get("queues", "inbox_version", fresh=True)
        try:
            return int(str(raw or 0).strip() or 0)
        except (TypeError, ValueError):
            from ark_relay.features import errwatch  # noqa: PLC0415
            _log_inbox.debug("状态库待办版本号格式不对：%r", raw)
            _log_inbox.warning("状态库里记录的待办版本号格式不对，按 0 处理", extra=errwatch.no_hold())
            return 0

    @property
    def applied_version(self) -> int:
        try:
            return self._read_applied_version()
        except (StateCorruptError, OSError):
            from ark_relay.features import errwatch  # noqa: PLC0415
            _log_inbox.warning("读不出已执行的待办版本号，本次按 0 返回", exc_info=True, extra=errwatch.no_hold())
            return 0

    def _remember(self, version: int) -> bool:
        try:
            self._store().set("queues", "inbox_version", str(version))
            return True
        except (StateCorruptError, OSError):
            _log_inbox.error("待办版本号 %s 写不进状态库，下次开机会重复执行这一批指令", version, exc_info=True)
            return False

    def poll(self) -> tuple[int, list[str]]:
        """拉取一次待办文件并在版本严格更新时应用，返回 `(当前版本号, 回执消息行)`。"""
        try:
            have = self._read_applied_version()
        except (StateCorruptError, OSError):
            _log_inbox.error("状态库读不出已执行待办版本号，本次跳过待办执行以免重复重跑", exc_info=True)
            self.last_fetch_ok = False
            return 0, []
        data = self._fetch_or_none()
        self.last_fetch_ok = data is not None
        if data is None:
            return have, []

        try:
            version = int(data.get("version") or 0)
        except (TypeError, ValueError):
            from ark_relay.features import errwatch  # noqa: PLC0415
            _log_inbox.warning("待办文件的版本号不是整数，忽略", extra=errwatch.no_hold())
            return have, []

        if version <= have:
            return have, []

        note = str(data.get("note") or "").strip()
        commands = data.get("commands")
        if not isinstance(commands, list):
            from ark_relay.features import errwatch  # noqa: PLC0415
            _log_inbox.warning("待办文件 v%s 缺少指令列表，忽略", version, extra=errwatch.no_hold())
            return have, []

        name = str(data.get("name") or "").strip()
        _log_inbox.info("收到待办 v%s（当前 v%s）：%s", version, have, note or "(无说明)")
        try:
            messages = self._apply(commands)
        except Exception as exc:  # noqa: BLE001
            _log_inbox.exception("待办 v%s 应用中途出错", version)
            messages = [f"✗ 应用中途出错：{exc}。出错前的指令已生效，出错后的没有；"
                        "这批指令不会再执行一遍——请核对设置，没生效的指令用新版本重发"]
        if not self._remember(version):
            messages.append("✗ 本批待办版本号未能写入状态库，下次会重跑，请尽快核对")
        head = texts.CONFIG_FAILED if receipt_failed(messages) else texts.INBOX_APPLIED
        title = f"{head}：{name}" if name else head
        body = [f"{both_clocks(datetime.now(tz=SERVER_TZ))} · {label_version(version)}"]
        if note:
            body += ["", note]
        return version, [title, "", *body, "", *messages]

    def _fetch_or_none(self) -> dict | None:
        """只查腾讯云 COS，绝不擅自覆写 self.url。"""
        return _fetch(self.url)

    def _apply(self, commands: list) -> list[str]:
        out: list[str] = []
        from ark_relay.features import hardlock  # noqa: PLC0415
        locked = hardlock.active(self.state_dir)

        for idx, cmd in enumerate(commands, 1):
            if not isinstance(cmd, dict):
                from ark_relay.features import errwatch  # noqa: PLC0415
                _log_inbox.debug("待办第 %d 条格式不是字典（%s）", idx, type(cmd).__name__)
                _log_inbox.warning("待办第 %d 条格式不对，已跳过", idx, extra=errwatch.no_hold())
                out.append(f"✗ 待办第 {idx} 条格式不是字典，已跳过")
                continue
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


_SUBMODULES = (_wire, _channel)


class _PhoneFacade(types.ModuleType):
    """门面同步代理：外部或测试在 `phone.<name>` 上打桩改写时自动同步到所有拥有该符号的子模块。"""

    def __getattr__(self, name: str):
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                return mod.__dict__[name]
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                setattr(mod, name, value)


sys.modules[__name__].__class__ = _PhoneFacade
