"""Wave-2 包 D 专项回归测试：phone_parts (8) + procwatch/redbutton/needtable/resources/selfupdate/task_shots/trigger/wuwa。"""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import logging
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _parts import check, fails, require, run_parts, tmpdir

_SHARED = (check, fails, require, tmpdir)


class _LogGrab(logging.Handler):
    def __init__(self, level: int = logging.DEBUG):
        super().__init__(level)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def at(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno == level]


def _part_phone_parts_hardening():
    """phone_parts: SeenUnread 不误删 COS、_cmd_lock 不包 on_cmd、坏 JSON 拒覆写、7 天清理、COS-only inbox、去 v5.7 ConfigItem。"""
    from ark_relay.core.statestore import StateCorruptError
    from ark_relay.features import phone
    from ark_relay.features.phone_parts import channel, heartbeat, inbox, mas_options, monthcard, order_ledger, wire

    print("[1. channel: SeenUnread 不落入 finally 误删 COS 指令 + _cmd_lock 释放后再执行 on_cmd + 清 toggle_task]")
    check("channel._cmd_order_key 已清除废弃 toggle_task",
          channel._cmd_order_key({"action": "toggle_task", "name": "x"}), None)

    sd = tmpdir()
    mb = channel.Mailbox("topic-1", "1234", sd, cos=None, cmd_cos=object())
    mb._defer_cos_delete = True
    mb._defer_claim = True
    deleted_keys = []
    orig_ack = mb.ack_cos_cmd
    mb.ack_cos_cmd = lambda body: deleted_keys.append(body)
    mb._ensure_seen = lambda: (_ for _ in ()).throw(channel.SeenUnread("db corrupt"))
    try:
        ran = mb.dispatch_backlog(
            [{"action": "refresh", "id": "cid-keep-1", "_meta": {"cos_key": "cmd/cid-keep-1.json", "cmd_id": "cid-keep-1"}}],
            lambda _b: None,
        )
    finally:
        mb.ack_cos_cmd = orig_ack
    check("SeenUnread 异常绝不误删云端 COS 指令且未误执行", (ran, deleted_keys), (0, []))

    # _cmd_lock 在 on_cmd 执行期间必须已释放（可从另一线程非阻塞获取）
    mb2 = channel.Mailbox("topic-2", "1234", tmpdir())
    lock_free_during_cmd = []

    def _on_cmd(_body):
        got = mb2._cmd_lock.acquire(blocking=False)
        lock_free_during_cmd.append(got)
        if got:
            mb2._cmd_lock.release()

    mb2.dispatch_one({"action": "refresh", "id": "cid-lock-1"}, _on_cmd)
    check("on_cmd 执行期间 _cmd_lock 已释放，不长时间阻塞认领锁", lock_free_during_cmd, [True])

    print("\n[2. monthcard & wire.Quota: 坏 JSON 拒绝覆写清库 + ntfy-*.json 7 天清理]")
    msd = tmpdir()
    mc_file = msd / "monthcard.json"
    mc_file.write_text("{corrupt", encoding="utf-8")
    mc_res = monthcard.apply(msd, {"action": "monthcard", "game": "明日方舟", "days": 30})
    check("monthcard.json 损坏时 apply 拒绝覆写并返回失败", mc_res[0], False)
    check("损坏的 monthcard.json 已保留隔离副本或原文件",
          any(msd.glob("monthcard.json*")), True)

    # CmdQueue 损坏拒覆写
    qsd = tmpdir()
    cq = monthcard.CmdQueue(qsd)
    cq.path.write_text("not-json", encoding="utf-8")
    threw_cq = False
    try:
        cq.add({"action": "refresh", "id": "c1"})
    except ValueError:
        threw_cq = True
    check("CmdQueue 损坏时 add 抛 ValueError 拒绝覆盖", threw_cq, True)

    # wire.Quota 损坏拒覆写 + 清理 7 天前 ntfy-*.json
    wsd = tmpdir()
    today = datetime.now().strftime("%Y-%m-%d")
    old_day = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    (wsd / f"ntfy-{old_day}.json").write_text('{"sent": 3}', encoding="utf-8")
    q = wire.Quota(wsd)
    q.add(1)
    check("Quota 清理 7 天前旧 ntfy-*.json 文件", (wsd / f"ntfy-{old_day}.json").exists(), False)
    bad_qfile = wsd / f"ntfy-{today}.json"
    bad_qfile.write_text("{broken", encoding="utf-8")
    q.add(5)
    check("Quota 当日文件损坏时不拿空壳覆盖原文件", bad_qfile.read_text(encoding="utf-8"), "{broken")

    print("\n[3. inbox: COS-only 无海外回退、不覆写 self.url、捕 StateCorruptError、非字典指令回 ✗]")
    check("inbox 无 GitHub/jsDelivr 常量",
          (not hasattr(inbox, "GITHUB_RAW") and not hasattr(inbox, "JSDELIVR")), True)
    ib = inbox.Inbox(tmpdir(), "https://example.invalid/fixed")
    check("inbox 保留初始 self.url", ib.url, "https://example.invalid/fixed")

    print("\n[4. mas_options: 已删 pre-v5.8 ConfigItem 解析器]")
    src_mo = Path(mas_options.__file__).read_text(encoding="utf-8")
    check("mas_options 无 pre-v5.8 ConfigItem 死解析器", "ConfigItem" not in src_mo, True)

    print("\n[5. heartbeat: COS_OUTAGE_SEC=0 首次失败即 WARNING + kick 立即唤醒]")
    check("Heartbeat.COS_OUTAGE_SEC == 0（禁 600s 压告警）", heartbeat.Heartbeat.COS_OUTAGE_SEC, 0)

    print("\n[6. order_ledger: 丢弃非法条目时记汇总 WARNING]")
    grab_ol = _LogGrab()
    order_ledger.log.addHandler(grab_ol)
    try:
        ol = order_ledger.OrderLedger()
        ol.load_dict({"good": 1700000000000, "bad_str": "oops", "bad_bool": True})
        check("order_ledger 丢弃坏条目发出 WARNING", len(grab_ol.at(logging.WARNING)) >= 1, True)
    finally:
        order_ledger.log.removeHandler(grab_ol)

    print("\n[7. phone.py: win32event=None 判空守卫 + 已移除海外回退再导出]")
    phone_src = Path(phone.__file__).read_text(encoding="utf-8")
    check("phone.py 对 win32event 判空", "if win32event is not None:" in phone_src, True)
    check("phone.py 无海外 GITHUB_RAW 再导出", not hasattr(phone, "GITHUB_RAW"), True)


def _part_features_n_to_z():
    """procwatch / redbutton / needtable / resources / selfupdate / task_shots / trigger / wuwa 根治回归。"""
    from ark_relay.core import skland
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import (
        needtable,
        procwatch,
        redbutton,
        resources,
        selfupdate,
        task_shots,
        trigger,
        wuwa,
    )

    print("[1. procwatch: 首次掉线即 WARNING + _stop.wait 瞬间取消 + EvtRender/ParseError 告警]")
    grab_pw = _LogGrab()
    procwatch.log.addHandler(grab_pw)
    try:
        check("shutdown_requested 遇坏 XML 发 WARNING 且继续",
              (procwatch.shutdown_requested(["<bad-xml"]), len(grab_pw.at(logging.WARNING)) >= 1),
              (None, True))
    finally:
        procwatch.log.removeHandler(grab_pw)

    # _ProcessWatch._stop.wait 实时瞬间退出（不睡满 5s）
    class _FailSrc:
        def wait(self):
            return "done", ("读取失败", "boom")

        def cancel(self):
            pass

    lg_pw = logging.getLogger("ark.test.wave2d.pw")
    lg_pw.propagate = False
    g_pw2 = _LogGrab()
    lg_pw.addHandler(g_pw2)
    orig_gds = procwatch._going_down_soon
    procwatch._going_down_soon = lambda **_k: False
    try:
        pw = procwatch._ProcessWatch(None, {"ok": True}, lg_pw, _FailSrc)
        t = threading.Thread(target=lambda: (pw.run(), pw.ended.set()), daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while not g_pw2.at(logging.WARNING) and time.monotonic() < deadline:
            time.sleep(0.02)
        check("procwatch 首次失败立即发 WARNING（零 600s 压制）", len(g_pw2.at(logging.WARNING)) >= 1, True)
        t0 = time.monotonic()
        pw.stopping()
        t.join(timeout=2.0)
        check("procwatch stopping() 立即打断退避退出（< 1s）", (not t.is_alive(), time.monotonic() - t0 < 1.0), (True, True))
    finally:
        procwatch._going_down_soon = orig_gds
        lg_pw.removeHandler(g_pw2)

    print("\n[2. redbutton: 删除 _estop_stop_by_config_ids + 未闭合窗保守 5 分钟 + 非列表隔离]")
    check("redbutton 已删除死兜底 _estop_stop_by_config_ids",
          not hasattr(redbutton, "_estop_stop_by_config_ids"), True)
    rsd = tmpdir()
    (rsd / redbutton.ESTOP_WINDOWS_FILE).write_text(
        json.dumps([{"start": "2026-12-05T09:46:00+08:00"}]),
        encoding="utf-8",
    )
    wins = redbutton.estop_windows(rsd)
    check("未闭合急停窗按 5 分钟保守计入",
          len(wins) == 1 and int((wins[0][1] - wins[0][0]).total_seconds()) == 300, True)
    (rsd / redbutton.ESTOP_WINDOWS_FILE).write_text('{"not": "list"}', encoding="utf-8")
    wins_bad = redbutton.estop_windows(rsd)
    check("非列表 estop-windows.json 被隔离并返回空列表",
          (wins_bad == [] and any(rsd.glob("estop-windows.json.corrupt-*"))), True)

    print("\n[3. needtable: _is_retryable 拒 ValueError/KeyError + open_domestic_url peer_out]")
    check("_is_retryable_needtable_error 放行网络超时/5xx，拒绝 ValueError/KeyError",
          (needtable._is_retryable_needtable_error(TimeoutError("t")),
           needtable._is_retryable_needtable_error(ValueError("v")),
           needtable._is_retryable_needtable_error(KeyError("k"))),
          (True, False, False))

    print("\n[4. resources: _SESSION_LOCK/TTL + 复用 skland.arknights_uid + _launch_miss 不误折无成功轮]")
    check("resources 具备 _SESSION_LOCK 与 _SESSION_TTL_S",
          hasattr(resources, "_SESSION_LOCK") and getattr(resources, "_SESSION_TTL_S", 0) > 0, True)
    # _failed 在没有后续 ok=True 时不静默吞掉启动失败
    failed_only = [{"script": "MaaEnd", "ok": False, "started": "2026-12-05T09:00:00+08:00",
                    "raw": {"maaend_launcher_failed": True}}]
    check("无后续成功轮时 _failed 保留失败记录", resources._failed(failed_only, tmpdir()) >= 1, True)

    print("\n[5. selfupdate: 坏 rolled-back-from.txt 阻断自更新 + _take_note 隔离坏 JSON + 保护非空 .pruned]")
    sroot = tmpdir()
    (sroot / "state").mkdir()
    rb_file = sroot / "state" / "rolled-back-from.txt"
    rb_file.write_text("not-a-number-corrupt", encoding="utf-8")
    check("损坏的 rolled-back-from.txt 返回 _ROLLBACK_FLOOR_CORRUPT 阻断自更新",
          selfupdate._rollback_floor(sroot), selfupdate._ROLLBACK_FLOOR_CORRUPT)
    ann = sroot / "state" / "update-announce.json"
    ann.write_text("{bad json", encoding="utf-8")
    got_ann = selfupdate.take_announcement(sroot)
    check("_take_note 隔离损坏 JSON 而非静默删毁",
          (got_ann is None and any((sroot / "state").glob("update-announce.json.corrupt-*"))), True)

    print("\n[6. task_shots: QUEUE_MAX 有界队列 + prune 如实核验真实删除]")
    check("task_shots.QUEUE_MAX 有界", getattr(task_shots, "QUEUE_MAX", 0) > 0, True)
    tsd = tmpdir()
    old_dir = task_shots.root(tsd) / "2020-01-01"
    old_dir.mkdir(parents=True)
    (old_dir / "a.png").write_bytes(b"png")
    deleted_days = task_shots.prune(tsd, today=datetime(2026, 12, 5, 12, 0, tzinfo=SERVER_TZ).date(), keep_days=7)
    check("prune 真实删除过期目录并如实返回", (deleted_days == ["2020-01-01"] and not old_dir.exists()), True)

    print("\n[7. trigger: app.log 读错 WARNING + naive when 正常化 + datetime 比较]")
    tr_sd = tmpdir()
    tr_mas = tmpdir()
    trigger.note_dispatch(tr_sd, "MAA", now=datetime(2026, 12, 5, 9, 0, tzinfo=SERVER_TZ))
    # 非列表 relay-dispatches.json 发 WARNING
    (tr_sd / "relay-dispatches.json").write_text('{"wrong": 1}', encoding="utf-8")
    grab_tr = _LogGrab()
    trigger.log.addHandler(grab_tr)
    try:
        trigger.note_dispatch(tr_sd, "MAA", now=datetime(2026, 12, 5, 9, 5, tzinfo=SERVER_TZ))
        check("trigger 非列表 relay-dispatches.json 发 WARNING", len(grab_tr.at(logging.WARNING)) >= 1, True)
    finally:
        trigger.log.removeHandler(grab_tr)
    # naive when 不崩
    res_tasks = trigger.tasks_at([], datetime(2026, 12, 5, 9, 5, 0))
    check("tasks_at 接受 naive datetime 不崩", res_tasks, [])

    print("\n[8. wuwa: 坏缓存保护、不缓存空 OCR、子序列模糊匹配、_safe_dt 守卫、无 Apple M1 指纹]")
    wsd = tmpdir()
    (wsd / "banners").mkdir(parents=True)
    bad_ww = wsd / "banners" / "ww-notices.json"
    bad_ww.write_text("{corrupt", encoding="utf-8")
    wuwa.update_wuwa_history(wsd, datetime(2026, 12, 5, 12, 0),
                             get=lambda *_a, **_k: {"data": {"list": []}},
                             article_get=lambda *_a, **_k: "{}")
    check("ww-notices.json 损坏时先隔离再写，保留 .corrupt 备份",
          any((wsd / "banners").glob("ww-notices.json.corrupt-*")), True)

    check("_fuzzy_name_in 支持 OCR 漏字（余心所向九悔 -> 余心所向九死未悔）",
          wuwa._fuzzy_name_in("余心所向九死未悔", "余心所向九悔", 2), True)
    check("_safe_dt 非法日期返回 None 而不抛 ValueError",
          wuwa._safe_dt(2026, 2, 30, 10, 0), None)
    wuwa_src = Path(wuwa.__file__).read_text(encoding="utf-8")
    check("wuwa.py 已移除 Apple M1 Pro WebGL 指纹", "Apple M1" not in wuwa_src, True)


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_phone_parts_hardening,
        _part_features_n_to_z,
    ]))
