"""手机远程控制与状态上报门面：统一重导出 `phone_parts/` 的 6 个职责子模块，对外保持 100% 接口兼容。

6 个职责子模块（位于 `ark_relay/features/phone_parts/`）：
1. `wire.py`        —— 信封打包/解包（含 `cmd_id` 跨通道去重）、`Quota`、COS 读写与 `cmd/*` 离线补收
2. `mas_options.py` —— AUTO-MAS 中文标注与可选项提取
3. `heartbeat.py`   —— `Heartbeat` 按需心跳与 COS 心跳同步
4. `monthcard.py`   —— 月卡到期登记/提醒 + 脚本运行时指令排队队列 `CmdQueue`
5. `inbox.py`       —— `Inbox` 离线待办（仅走国内腾讯云 COS `relay/queue/config.json`）
6. `channel.py`     —— `Mailbox`（ntfy 长连接 + 断流/42908 退避 COS 补收）、指令编排与 `StatePusher`
"""
from __future__ import annotations

import contextlib
import logging
import sys
import threading
import time
import types
from pathlib import Path

try:
    import win32event
except ImportError:
    win32event = None  # type: ignore[assignment]

from ark_relay.core.config import atomic_write_text
from ark_relay.features.phone_parts import (
    channel as _channel,
    heartbeat as _heartbeat,
    inbox as _inbox,
    mas_options as _mas_options,
    monthcard as _monthcard,
    wire as _wire,
)
from ark_relay.features.phone_parts.channel import (
    STOP_PUSHED_FILE,
    STOP_WHY,
    Mailbox,
    StatePusher,
    _make_phone_cmd,
    boot_backlog,
    clear_stop_pushed,
    state_payload,
)
from ark_relay.features.phone_parts.heartbeat import Heartbeat
from ark_relay.features.phone_parts.wire import diag_cos, state_cos

log = logging.getLogger("ark.phone")


def _start_phone_channel(svc, cfg, engine, notifier, log):
    """拉起整条手机通道：信箱（ntfy + COS cmd/*）、按需心跳、状态防抖推送与两个后台守护线程。"""
    # 主状态写入 COS，ntfy 仅发短通知；同时挂载离线指令只写桶供开机与断流补收
    box = Mailbox(cfg.phone_topic, cfg.phone_pin, cfg.state_dir, cos=state_cos(cfg))
    if hasattr(box, "cmd_cos") and box.cmd_cos is None:
        box.cmd_cos = diag_cos(cfg)
    if hasattr(box, "_defer_cos_delete"):
        box._defer_cos_delete = True
    if hasattr(box, "_defer_claim"):
        box._defer_claim = True
    svc._mailbox = box
    clear_stop_pushed(cfg.state_dir)

    state_lock = threading.RLock()

    def publish_state(why: str) -> bool:
        if not box.enabled:
            return False
        with state_lock:
            ok, _payload, _why_not = send_state(box, cfg, why, log)
            return ok

    push_state = StatePusher(publish_state)
    svc._push_state = push_state
    engine._push_state = push_state

    hb = Heartbeat(box.topic, cfg.state_dir, cos=box.cos)
    run_phone_cmd = _make_phone_cmd(engine, notifier, log, hb, push_state, cfg.state_dir,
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
            kept = boot_backlog(cmds, log, started)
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
    quiet = snapshot.no_process_query() if why in StatePusher.NEVER_HELD else contextlib.nullcontext()
    box_lock = getattr(box, "_publish_lock", None)
    try:
        with quiet:
            payload = state_payload(cfg, cfg.state_dir)
        with (box_lock if box_lock is not None else contextlib.nullcontext()):
            ok = box.publish(payload)
            err = getattr(box, "last_error", "") or ""
    except Exception as exc:
        log.warning("状态没能上报到手机（%s）", why, exc_info=True)
        return False, payload, f"{type(exc).__name__}: {exc}"[:160]
    if ok:
        log.info("📱 已上报状态到手机（%s；今天 ntfy 已用 %d 条）", why, box.quota.total())
        try:
            from ark_relay.features import macpush  # noqa: PLC0415
            macpush.flush_after_network_ok(cfg)
        except Exception:
            log.info("报警直送 Mac 的补交没起来", exc_info=True)
        if why == STOP_WHY:
            try:
                atomic_write_text(
                    Path(cfg.state_dir) / STOP_PUSHED_FILE, time.strftime("%Y-%m-%d %H:%M:%S\n"))
            except OSError:
                log.warning("停止前那份送到了，记号没写下，关机时看门服务会再发一次", exc_info=True)
        return True, payload, ""
    log.warning("状态没能上报到手机（%s）：%s；手机上留着上一份状态", why, err or "原因没说")
    return False, payload, err or "原因没说"


_SUBMODULES = (_wire, _mas_options, _heartbeat, _monthcard, _inbox, _channel)


class _PhoneFacade(types.ModuleType):
    """门面同步代理：外部或测试在 `phone.<name>` 上打桩改写时自动同步到所有拥有该符号的子模块。"""

    def __getattr__(self, name: str):
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                return mod.__dict__[name]
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value) -> None:
        if name == "_last_good":
            with _inbox._LAST_GOOD_LOCK:
                _inbox._last_good = value
            return
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                setattr(mod, name, value)


sys.modules[__name__].__class__ = _PhoneFacade
