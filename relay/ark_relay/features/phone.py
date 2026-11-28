"""手机远程控制与状态上报门面：统一重导出 `phone_parts/` 的 6 个职责子模块，对外保持 100% 接口兼容。

6 个职责子模块（位于 `ark_relay/features/phone_parts/`）：
1. `wire.py`        —— 信封打包/解包（含 `cmd_id` 跨通道去重）、`Quota`、COS 读写与 `cmd/*` 离线补收
2. `mas_options.py` —— AUTO-MAS 中文标注与可选项提取
3. `heartbeat.py`   —— `Heartbeat` 按需心跳与 COS 心跳同步
4. `monthcard.py`   —— 月卡到期登记/提醒 + 脚本运行时指令排队队列 `CmdQueue`
5. `inbox.py`       —— `Inbox` 离线待办（`queue/config.json` COS 命中即止，GitHub 4 门默认关闭）
6. `channel.py`     —— `Mailbox`（ntfy 长连接 + 断流/42908 退避 COS 补收）、指令编排与 `StatePusher`
"""
from __future__ import annotations

import contextlib
import logging
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import boot_stages
try:
    import win32event
except ImportError:
    win32event = None  # type: ignore[assignment]

from ark_relay.core.config import SERVER_TZ, atomic_write_text
from ark_relay.features.commands import apply_command
from ark_relay.features.phone_parts import (
    channel as _channel,
    heartbeat as _heartbeat,
    inbox as _inbox,
    mas_options as _mas_options,
    monthcard as _monthcard,
    wire as _wire,
)
from ark_relay.features.phone_parts.channel import (
    LIVE_ONLY_ACTIONS,
    REFRESH_ANSWERED_SEC,
    STOP_PUSHED_FILE,
    STOP_WHY,
    Mailbox,
    StatePusher,
    _before,
    _cmd_order_key,
    _cmd_order_ts,
    _last_error,
    _machine_check,
    _make_phone_cmd,
    _monthcard_stamp_at,
    _phone_answer,
    _phone_enqueue,
    _phone_execute,
    _phone_stamp_sent,
    _push_farm_trouble,
    boot_backlog,
    clear_stop_pushed,
    mailbox_status,
    receipt_target,
    state_payload,
    stop_pushed,
)
from ark_relay.features.phone_parts.heartbeat import HB_COS_SEC, Heartbeat
from ark_relay.features.phone_parts.inbox import (
    COS_DOOR,
    COS_INBOX_KEY,
    DEFAULT_URL,
    GITHUB_FALLBACK_ENV,
    Inbox,
    _alternates,
    _cos_client,
    _fetch,
    _fetch_cos_once,
    _fetch_once,
    _github_fallback_enabled,
    _got_on_retry,
    _log_inbox,
    _netloc,
    label_version,
    receipt_failed,
)
from ark_relay.features.phone_parts.mas_options import (
    SHOWN,
    _CLASS,
    _CLASS_OF,
    _DEF,
    _ITEM_HEAD,
    _OPTS,
    _QUOTED,
    _SEC_KEY,
    _TOP_LEVEL,
    _PydanticModelIndex,
    _ast_dotted,
    _ast_field_desc,
    _ast_group_type,
    _ast_literal_options,
    _ast_str,
    _call_args,
    _helpers,
    _is_skipped_annotation,
    _items,
    _mas_labels,
    _mas_model_files,
    _options,
    _pydantic_labels,
)
from ark_relay.features.phone_parts.monthcard import (
    CMD_QUEUE_DONE_KEEP,
    CMD_QUEUE_FILE,
    DAYS,
    DISPATCHING_ACTIONS,
    FILE,
    MAX_ADD,
    MAX_AHEAD,
    MAX_LEFT,
    QUEUED,
    RESENT,
    SAME,
    WARN_DAYS,
    CmdQueue,
    _CMD_QUEUE_LOCK,
    _MONTHCARD_LOCK,
    _content,
    _int,
    _iso_date,
    _item_keys,
    _line,
    _load,
    _log_monthcard,
    _md,
    _parse_monthcard_cmd,
    _save,
    _status_from,
    _today,
    _when,
    apply,
    cmd_expired,
    cmd_key,
    due_items,
    due_notice,
    item_sent,
    mark_sent,
    status,
)
from ark_relay.features.phone_parts.wire import (
    BLIND_KEEP,
    COS_CMD_MAX_AGE,
    COS_CMD_PREFIX,
    COS_FALLBACK_BACKOFF,
    COS_FETCH_BUDGET_SEC,
    COS_IMMEDIATE_ACTIONS,
    COS_IMMEDIATE_MAX_AGE,
    COS_LIVE_MAX_AGE,
    COS_LIVE_ONLY_ACTIONS,
    COS_ONLINE_SWEEP_SEC,
    COS_TIMEOUT,
    HB_CRAWL_SEC,
    HB_FAST_UNTIL,
    HB_KICK_GAP,
    HB_SLOW_SEC,
    HB_SLOW_UNTIL,
    HB_STOP_AT,
    HEARTBEAT_SEC,
    MARK_SAVE_SEC,
    MAX_AGE,
    NOTICE_STOP_AT,
    NTFY,
    NTFY_ACCOUNT,
    NTFY_CACHE_SEC,
    NTFY_DAILY_LIMIT,
    QUOTA_SYNC_SEC,
    SEEN_KEEP,
    SEEN_WAIT_WHY,
    STATE_PREFIX,
    WATCH_LEASE_SEC,
    Quota,
    SeenUnread,
    _QUIET_ACTIONS,
    _UA,
    _bj,
    _idle_timeout,
    _ntfy_code,
    _retry_after,
    _why,
    cmd_dedup_id,
    cos_action_max_age,
    cos_cmd_key,
    cos_delete,
    cos_get,
    cos_list,
    cos_put,
    diag_cos,
    fetch_cos_cmds,
    hb_key,
    make_cmd_id,
    ntfy_account,
    pack,
    pack_chunks,
    stale_cmd,
    stamp,
    state_cos,
    state_key,
    unpack,
)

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

    tally: dict = {"since": time.time(), "n": 0, "ok": 0, "routes": {}, "failed": []}
    tally_lock = threading.RLock()
    beat: list = []

    def _judge_state(why: str, payload, ok: bool, last_error: str, tally_snap: dict) -> None:
        try:
            from ark_relay.features import maintenance as _maint  # noqa: PLC0415
            quota = box.quota
            hb_now = beat[0] if beat else None
            ctx = {"state": payload, "why": why, "ok": ok, "error": last_error, "tally": tally_snap,
                   "mailbox": box.report() if hasattr(box, "report") else {},
                   "heartbeat": hb_now.cos_report() if hasattr(hb_now, "cos_report") else {},
                   "quota": {"day": quota.day(), "total": quota.total(), "own": quota.own(),
                             "full": quota.full(), "raw": quota.read()},
                   "maintenance": _maint.stats()}
        except Exception:
            log.exception("上机核对（phone_state）没能做")
            return
        _machine_check(cfg.state_dir, "phone_state", ctx, None if why == "停止前" else notifier, log)
        if why == "关机前":
            with tally_lock:
                tally.update(since=time.time(), n=0, ok=0, routes={}, failed=[],
                             base={"heartbeat": ctx["heartbeat"], "maintenance": ctx["maintenance"]})

    def publish_state(why: str) -> bool:
        if not box.enabled:
            return False
        with tally_lock:
            tally["n"] += 1
            now_stamp = datetime.now(tz=SERVER_TZ).strftime("%H:%M:%S")
            ok, payload, why_not = send_state(box, cfg, why, log)
            if ok:
                tally["ok"] += 1
                route = getattr(box, "last_route", "") or "没说走哪条"
                tally["routes"][route] = tally["routes"].get(route, 0) + 1
                last_error = ""
            else:
                tally["failed"].append((now_stamp, why, why_not))
                last_error = why_not
            tally_snap = {**tally, "routes": dict(tally["routes"]), "failed": list(tally["failed"])}
            _judge_state(why, payload, ok, last_error, tally_snap)
            return ok

    push_state = StatePusher(publish_state)
    svc._push_state = push_state
    engine._push_state = push_state

    hb = Heartbeat(box.topic, cfg.state_dir, cos=box.cos)
    beat.append(hb)
    run_phone_cmd = _make_phone_cmd(engine, notifier, log, hb, push_state, cfg.state_dir,
                                    wake=getattr(svc, "wake", None))
    engine._phone_drain = run_phone_cmd.drain

    boot_stages.ensure_automas(notifier=notifier)
    started = getattr(getattr(engine, "_started_at", None), "timestamp", lambda: None)()

    def run_backlog(cmds) -> None:
        with push_state.held():
            if hasattr(box, "dispatch_backlog"):
                box.dispatch_backlog(cmds, run_phone_cmd, started=started, log=log)
                return
            kept = boot_backlog(cmds, log, started)
            kept_ids = {id(b) for b in kept}
            for body in cmds:
                try:
                    if id(body) in kept_ids:
                        run_phone_cmd(body)
                finally:
                    # 开机补收的 COS 离线指令在执行完（或过期丢弃）后立即删除云端对象
                    if hasattr(box, "ack_cos_cmd"):
                        box.ack_cos_cmd(body)

    push_state("开机")
    if box.enabled:
        def _stopped() -> bool:
            return (
                win32event.WaitForSingleObject(svc.stop_event, 0)
                == win32event.WAIT_OBJECT_0
            )

        if hasattr(box, "_boot_async"):
            box._boot_async = True

        def _boot_backlog_worker() -> None:
            try:
                run_backlog(box.fetch())
            except Exception:
                log.exception("开机补收手机离线积压指令没成功，实时通道照常运行")
            finally:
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
            _inbox._last_good = value
            return
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                setattr(mod, name, value)


sys.modules[__name__].__class__ = _PhoneFacade

# 保留测试或外部脚本直接访问的模块引用（不进 __all__，仅避免静态检查报无用导入）。
_COMPAT_REFS = (
    urllib,
    apply_command,
    _CLASS, _CLASS_OF, _DEF, _ITEM_HEAD, _OPTS, _QUOTED, _SEC_KEY, _TOP_LEVEL,
    _PydanticModelIndex, _ast_dotted, _ast_field_desc, _ast_group_type,
    _ast_literal_options, _ast_str, _call_args, _helpers, _is_skipped_annotation,
    _items, _mas_labels, _mas_model_files, _options, _pydantic_labels,
    _MONTHCARD_LOCK, _int, _iso_date, _line, _load, _log_monthcard, _md,
    _parse_monthcard_cmd, _save, _status_from, _today, _when,
    _alternates, _cos_client, _fetch, _fetch_cos_once, _fetch_once,
    _github_fallback_enabled, _got_on_retry, _log_inbox, _netloc,
    _before, _cmd_order_key, _cmd_order_ts, _machine_check, _make_phone_cmd, _monthcard_stamp_at,
    _phone_answer, _phone_enqueue, _phone_execute, _phone_stamp_sent,
    _push_farm_trouble,
)

__all__ = [
    'log', '_last_error', 'REFRESH_ANSWERED_SEC', 'StatePusher', 'mailbox_status', 'state_payload',
    'BLIND_KEEP', 'COS_CMD_MAX_AGE', 'COS_CMD_PREFIX', 'COS_FALLBACK_BACKOFF', 'COS_FETCH_BUDGET_SEC',
    'COS_IMMEDIATE_ACTIONS', 'COS_IMMEDIATE_MAX_AGE', 'COS_LIVE_MAX_AGE', 'COS_LIVE_ONLY_ACTIONS',
    'COS_ONLINE_SWEEP_SEC', 'COS_TIMEOUT',
    'MARK_SAVE_SEC', 'MAX_AGE', 'NTFY', 'NTFY_CACHE_SEC', 'SEEN_KEEP', 'SEEN_WAIT_WHY',
    '_QUIET_ACTIONS', '_UA', '_bj', 'cmd_dedup_id', 'cos_action_max_age', 'cos_cmd_key',
    'make_cmd_id', 'pack', 'pack_chunks',
    'stale_cmd', 'stamp', 'unpack',
    'HB_CRAWL_SEC', 'HB_FAST_UNTIL', 'HB_KICK_GAP', 'HB_SLOW_SEC', 'HB_SLOW_UNTIL', 'HB_STOP_AT',
    'HEARTBEAT_SEC', 'NOTICE_STOP_AT', 'NTFY_ACCOUNT', 'NTFY_DAILY_LIMIT', 'QUOTA_SYNC_SEC',
    'WATCH_LEASE_SEC', 'Quota', 'SeenUnread', '_idle_timeout', '_ntfy_code', '_retry_after',
    '_why', 'ntfy_account',
    'STATE_PREFIX', 'cos_delete', 'cos_get', 'cos_list', 'cos_put', 'diag_cos', 'fetch_cos_cmds',
    'hb_key', 'state_cos', 'state_key',
    'Mailbox', 'HB_COS_SEC', 'Heartbeat', 'SHOWN',
    'DAYS', 'WARN_DAYS', 'MAX_ADD', 'MAX_LEFT', 'FILE', 'MAX_AHEAD',
    'apply', 'status', 'due_items', 'due_notice', 'mark_sent',
    'CMD_QUEUE_DONE_KEEP', 'CMD_QUEUE_FILE', 'DISPATCHING_ACTIONS', 'QUEUED', 'RESENT', 'SAME',
    '_CMD_QUEUE_LOCK', '_content', '_item_keys', 'CmdQueue', 'cmd_expired', 'cmd_key', 'item_sent',
    'COS_DOOR', 'COS_INBOX_KEY', 'DEFAULT_URL', 'GITHUB_FALLBACK_ENV', 'Inbox',
    'label_version', 'receipt_failed',
    'LIVE_ONLY_ACTIONS', 'STOP_WHY', 'STOP_PUSHED_FILE', 'boot_backlog', 'clear_stop_pushed',
    'receipt_target', 'send_state', 'stop_pushed',
]
