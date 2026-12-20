"""Stop-push delivery resilience under slow or stalled network conditions."""
from __future__ import annotations

# ruff: noqa: PLC0415
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, run_parts, tmpdir


def _part_stop_post_budget():
    from email.utils import formatdate
    from unittest.mock import MagicMock, Mock, patch
    from urllib.error import HTTPError

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import app_main
    from ark_relay.features.phone_parts import channel as ch

    box = ch.Mailbox("arktest-topic", "1234", tmpdir(), cos=object())
    box._sleep = Mock()
    ok = MagicMock()
    ok.__enter__.return_value.status = 200
    with patch.object(ch.time, "monotonic", return_value=10), patch.object(ch.time, "time", return_value=0):
        app_main._stop_notice_limits(box, 10)
        for hint in ("30", formatdate(45, usegmt=True)):
            busy = HTTPError("https://x.invalid", 503, "busy", {"Retry-After": hint}, None)
            with (patch.object(ch, "cos_put", return_value=None) as put,
                  patch("urllib.request.urlopen", side_effect=[busy, ok]) as post, patch.object(ch.log, "warning") as warn):
                check("停止时不能抢跑 Retry-After，COS 成功仍保留单边告警", (
                    box.publish({"at": 1}), put.call_args.args[-1] < 6, post.call_count, box._sleep.called,
                    warn.call_count), (True, True, 1, False, 1))
        with (patch.object(box.quota, "add", side_effect=OSError("disk full")),
              patch("urllib.request.urlopen", return_value=ok) as post, patch.object(ch.log, "exception") as alarm):
            check("已送达后记账失败只报错、不重发", (box._post(b"x", "state"), post.call_count, alarm.call_count),
                  (True, 1, 1))
        box.stop_deadline = 12
        box._sleep.side_effect = lambda _: setattr(box, "stop_deadline", 10)
        with patch("urllib.request.urlopen", side_effect=[TimeoutError(), ok]) as post:
            check("只剩两秒就只给两秒，退避超时不再发也不再开下一片", (
                box._post(b"x", "state"), box._post(b"y", "state"), post.call_count, post.call_args.kwargs["timeout"]),
                (False, False, 1, 2))


def _part_preupdate_final_alert():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import boot_stages as boot
    from ark_relay.features import preupdate as pu

    cfg = SimpleNamespace(automas_dir=tmpdir(), state_dir=tmpdir())
    version = "v5.10.0"
    current = {"version_name": version}
    paths = set(pu._MAS_CORE_PATHS + pu._MAS_V510_UPDATE_PATHS)
    with (patch.multiple(boot, _stop_requested=lambda: False, _seconds_to_next_queue=lambda *_: 9999,
                         await_backend=lambda *_: (True, 0)),
          patch.multiple(pu, going_down=lambda: False, wanted_today=lambda _, kind=None: bool(kind),
                         should_run=lambda *_: True, _mas_update_settings=lambda _: {}, _live_version=lambda: version),
          patch.object(pu.log, "warning") as early):
        for answers, schema, alerts in (([TimeoutError(), current], paths, 0), ([TimeoutError()] * 2, paths, 1),
                                        ([current] * 2, None, 1)):
            log, notifier = Mock(), Mock()
            notifier.send.return_value = []
            with (patch.object(pu, "_mas_openapi_paths", return_value=schema),
                  patch.object(pu, "_mas_query_mirrorchyan", side_effect=answers) as query, patch.object(pu, "mark_run") as mark):
                boot._stage_preupdate(cfg, notifier, log)
                check("预更新仅最终未确认告警，且状态不能记为已确认", (
                    query.call_count, early.call_count, notifier.send.call_count, log.warning.call_count,
                    mark.call_args.kwargs["clean"]), (2, 0, alerts, alerts, not alerts))
        carry, problems = {"from": version, "to": "v5.10.1"}, []
        with (patch.object(pu, "_wait_for_version", return_value="v5.10.1"),
              patch.object(pu, "_mas_openapi_paths", return_value=paths) as schema_check,
              patch.object(pu, "_mas_query_mirrorchyan") as query):
            result = pu.run_automas(cfg.automas_dir, problems=problems, carry=carry)
            check("安装已启动只补验结果，不重复走下载和安装", (
                "已更新" in result, query.call_count, schema_check.call_count, carry, problems), (True, 0, 1, {}, []))


def _part_stop_push_slow_network():
    import os
    import socket
    import threading
    import time
    import urllib.request

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    DATA = tmpdir()
    (DATA / "state").mkdir()
    os.environ.update(ARK_HOME=str(DATA), ARK_PHONE_TOPIC="arktest-topic", ARK_PHONE_PIN="1234",
                      SKLAND_TOKEN="test-token")
    for _k in ("ARK_LOG_FILE", "ARK_STATE_DIR", "ARK_AUTOMAS_DIR"):
        os.environ.pop(_k, None)
    LOG = DATA / "relay.log"
    SCALE = 0.05

    import app_main
    from ark_relay.core import skland
    from ark_relay.features import commands, errwatch, maintenance, phone, phone as mailbox, redbutton as mas_client

    print("[4. defaults before stop-push touches anything]")
    check("Mailbox notice: 20 s an operation", mailbox.Mailbox.POST_TIMEOUT, 20)
    check("Mailbox: two tries", mailbox.Mailbox.ATTEMPTS, 2)
    check("official sites: 20 s, two tries", (maintenance.GET_TIMEOUT, maintenance.GET_ATTEMPTS), (20, 2))
    check("Skland: 20 s, two tries", (skland._TIMEOUT, skland._ATTEMPTS), (20, 2))

    # ---------------------------------------------------------------- the faked wire

    calls = {"mas": 0, "ntfy": 0, "cos": 0, "other": 0}
    waited: list[float] = []      # the unscaled seconds each faked operation waited, this run
    cos_hangs = [False]
    cos_release = threading.Event()
    ntfy_ok_on = [0]              # >0 时第 N 次 ntfy 请求返回 200（用于模拟首包 TLS 超时后二次送达）


    class _OkResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False


    def scaled_sleep(s: float) -> None:
        waited.append(s)
        time.sleep(s * SCALE)


    skland._sleep = scaled_sleep
    real_mb_init = mailbox.Mailbox.__init__

    def _mb_init(self, *a, **k):
        real_mb_init(self, *a, **k)
        self._sleep = scaled_sleep

    mailbox.Mailbox.__init__ = _mb_init


    def mas_post(path, body=None, timeout=20):
        """AUTO-MAS is gone: Windows answers a refused local connect after about 2 s."""
        calls["mas"] += 1
        waited.append(2)
        time.sleep(2 * SCALE)
        raise ConnectionRefusedError(10061, "refused")


    commands.mas_post = mas_client.mas_post = mas_post


    def urlopen(req, timeout=None, **kw):
        """模拟 ntfy 与外网超时；当 ntfy_ok_on[0] > 0 时，第 N 次 ntfy 返回 200。"""
        url = req.full_url if hasattr(req, "full_url") else str(req)
        is_ntfy = url.startswith(phone.NTFY)
        calls["ntfy" if is_ntfy else "other"] += 1
        if is_ntfy and ntfy_ok_on[0] and calls["ntfy"] >= ntfy_ok_on[0]:
            return _OkResp()
        waited.append(timeout or 60)
        time.sleep((timeout or 60) * SCALE)
        if is_ntfy and ntfy_ok_on[0]:
            raise socket.timeout("_ssl.c:1064: The handshake operation timed out")
        raise socket.timeout("timed out")


    urllib.request.urlopen = urlopen


    def cos_put(cos, key, data, timeout, **kw):
        calls["cos"] += 1
        if cos_hangs[0]:
            cos_release.wait(1000)    # a DNS lookup: no socket time-out covers it
        return None                   # stored


    mailbox.cos_put = cos_put
    phone.state_cos = lambda cfg: object()
    real_payload = phone.state_payload
    # The real state, padded to the 15:42 size class (over INLINE_MAX: COS, then the notice).
    phone.state_payload = lambda cfg, sd: {**real_payload(cfg, sd), "pad": os.urandom(9000).hex()}


    def settle():
        """Let a send that outlived its process's time finish before the next case reads the log."""
        for t in threading.enumerate():
            if t.name == "stop-push":
                t.join(30)
        phone.clear_stop_pushed(DATA / "state")


    # The send's own time only: the errwatch drain after it is a bounded step of its
    # own (errwatch.drain, inside the watchdog's margin).
    errwatch.drain = lambda timeout=0: None

    def run(wait_s, limits=True, settled=True):
        """settled=False: read the outcome while a send still hangs (the caller settles)."""
        for k in calls:
            calls[k] = 0
        waited.clear()
        before = LOG.read_text(encoding="utf-8") if LOG.exists() else ""
        real_limits = app_main._stop_push_limits
        if not limits:
            app_main._stop_push_limits = lambda *args: None
        t0 = time.monotonic()
        try:
            code = app_main.stop_push(wait_s=wait_s)
        finally:
            app_main._stop_push_limits = real_limits
        took = time.monotonic() - t0
        marker = phone.stop_pushed(DATA / "state")
        if settled:
            settle()
        return code, took, LOG.read_text(encoding="utf-8")[len(before):], marker


    BUDGET = app_main.STOP_PUSH_WAIT_S * SCALE

    print("[1. the 15:42 run: old limits, AUTO-MAS dead, ntfy never answers -> runs out its time]")
    code, took, new, _ = run(BUDGET, limits=False)
    check("not sent: exit code 1", code, 1)
    check("the 15:42:28 line", "状态没能上报到手机（停止前）：看门服务等了" in new, True)
    check("AUTO-MAS not asked even without stop-push's limits", calls["mas"], 0)
    check("the timing line says the send did not finish", "还没发完" in new.split("看门服务代发用时：", 1)[-1], True)

    print("[2. stop-push's limits: the same wire -> sent well inside the budget]")
    REAL_WORK_S = 10.0
    code, took, new, marker = run(BUDGET + REAL_WORK_S)
    check("sent: exit code 0", code, 0)
    check(f"its waits add up to {sum(waited):g} s ({waited}), under half the {app_main.STOP_PUSH_WAIT_S} s "
      f"(wall clock {took:.2f} s, real work included)", sum(waited) < app_main.STOP_PUSH_WAIT_S / 2, True)
    check("the success line #11 reads", "📱 已上报状态到手机（停止前；" in new, True)
    check("no failure line", "状态没能上报到手机" in new, False)
    check("marker left for the relay-side skip", marker, True)
    check("AUTO-MAS not called at all (the backend is gone)", calls["mas"], 0)
    check("ntfy tried twice under stop-push limits", calls["ntfy"], app_main.STOP_PUSH_NOTICE_ATTEMPTS)
    check("Skland tried once (no retry under stop-push limits)", calls["other"], 1)
    check("stored on COS once", calls["cos"], 1)
    check("the timing line names COS and the end", ("存腾讯云到" in new and "发完到" in new), True)
    check("the notice's miss is said, as delivered through COS",
          "状态的通知没发到手机信箱，状态已存到腾讯云" in new, True)

    print("[3. COS hangs as well (DNS): gives up at its time with the failure line]")
    cos_hangs[0] = True
    code, took, new, marker = run(1.0, settled=False)
    cos_hangs[0] = False
    cos_release.set()
    settle()
    check("not sent: exit code 1", code, 1)
    check(f"took {took:.2f} s: at its time, not later", 0.9 < took < 2.5, True)
    check("the failure line", "状态没能上报到手机（停止前）：看门服务等了 1 秒还没发完" in new, True)
    check("no marker", marker, False)

    print("[4. the limits are stop-push's alone]")
    fresh_mb = mailbox.Mailbox("t", "p", DATA / "state")
    check("a new Mailbox still has 20 s, two tries, 3.0 s retry",
          (fresh_mb.POST_TIMEOUT, fresh_mb.ATTEMPTS, fresh_mb.RETRY_AFTER), (20, 2, 3.0))
    check("stop-push's own: sites 4 s one try, Skland 4 s one try",
          (maintenance.GET_TIMEOUT, maintenance.GET_ATTEMPTS, skland._TIMEOUT, skland._ATTEMPTS),
          (app_main.STOP_PUSH_SITE_S, 1, app_main.STOP_PUSH_SKLAND_S, 1))
    notice_worst = (app_main.STOP_PUSH_NOTICE_S * app_main.STOP_PUSH_NOTICE_ATTEMPTS
                    + app_main.STOP_PUSH_NOTICE_RETRY_S * (app_main.STOP_PUSH_NOTICE_ATTEMPTS - 1))
    worst = app_main.STOP_PUSH_SKLAND_S + app_main.STOP_PUSH_SITE_S * 3 + mailbox.Mailbox.COS_TIMEOUT + notice_worst
    check(f"one hung op per step still fits: {worst:g} s < {app_main.STOP_PUSH_WAIT_S} s",
          worst < app_main.STOP_PUSH_WAIT_S, True)
    check(f"ntfy worst-case {notice_worst:g} s fits inside host stop-push window {app_main._HOST_STOP_PUSH_WAIT_S} s",
          notice_worst < app_main._HOST_STOP_PUSH_WAIT_S, True)

    print("[5. ntfy 首次跨境 TLS 握手超时、第 2 次成功：零告警正常送达]")
    ntfy_ok_on[0] = 2
    try:
        code, took, new, marker = run(BUDGET + REAL_WORK_S)
    finally:
        ntfy_ok_on[0] = 0
    check("sent on 2nd ntfy try: exit code 0", code, 0)
    check("ntfy called twice", calls["ntfy"], 2)
    check("marker left", marker, True)
    check("success line logged", "📱 已上报状态到手机（停止前；" in new, True)
    check("retry success info logged", "发到手机信箱第一次没成，1 秒后再发一次，发出去了" in new, True)
    check("no degraded phone-channel warning", "状态的通知没发到手机信箱" in new, False)

    print("[6. SvcStop 收紧 box 超时并保留重试]")
    import types

    fake_w32 = types.SimpleNamespace(SetEvent=lambda ev: None)
    orig_w32 = sys.modules.get("win32event")
    orig_timer = app_main.threading.Timer
    sys.modules["win32event"] = fake_w32

    class _NoopTimer:
        def __init__(self, *a, **k):
            self.daemon = False

        def start(self):
            pass

    app_main.threading.Timer = _NoopTimer
    try:
        host = object.__new__(app_main.AppHost)
        host._stop_once = threading.Lock()
        host._stop_how = "Windows 关机"
        host._stop_asked = threading.Event()
        host._stop_pushed = threading.Event()
        host.stop_event = object()
        seen_limits = []
        closed = [False]
        fake_box = types.SimpleNamespace(
            POST_TIMEOUT=20, ATTEMPTS=2, RETRY_AFTER=3.0,
            close=lambda: closed.__setitem__(0, True),
        )
        host._mailbox = fake_box
        host._push_state = lambda why: seen_limits.append(
            (why, fake_box.POST_TIMEOUT, fake_box.ATTEMPTS, fake_box.RETRY_AFTER)
        )
        host.SvcStop()
        check("SvcStop tightened box before push", seen_limits, [("停止前", 4, 2, 1.0)])
        check("SvcStop closed box after push", closed[0], True)
        check("SvcStop set _stop_pushed", host._stop_pushed.is_set(), True)
    finally:
        app_main.threading.Timer = orig_timer
        if orig_w32 is None:
            sys.modules.pop("win32event", None)
        else:
            sys.modules["win32event"] = orig_w32


def _part_netretry_budget_overshoot():
    """netretry.call() must never pass timeout <= 0 after a timer overshoot in sleep()."""
    import socket

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ark_relay.core import notify as netretry

    class _FixedRng:
        def __init__(self, val: float):
            self.val = val

        def uniform(self, lo: float, hi: float) -> float:
            return min(hi, max(lo, self.val))

    netretry._rng = _FixedRng(0.5)
    print("[sleep 定时器过冲：预算耗尽时直接重抛原异常，绝不把 <= 0 传给 socket.settimeout]")
    for label, overshoot in (("负剩余（过冲 0.2s）", 0.2), ("零剩余（恰好卡死边界）", 0.0)):
        t = [0.0]
        seen: list[float] = []

        def clock():
            return t[0]

        def sleep_overshoot(s):
            # Remaining budget before sleep was 0.1 s (limit=2.0, attempt0=1.4, pause=0.5).
            t[0] += s + 0.1 + overshoot

        def fn(timeout_s: float):
            seen.append(timeout_s)
            with socket.socket() as sock:
                sock.settimeout(timeout_s)
            t[0] += 1.4
            raise ConnectionResetError(10054, "peer reset")

        try:
            netretry.call(fn, "写测试", 2.0, detail="https://x.invalid", clock=clock, sleep=sleep_overshoot)
            caught = None
        except Exception as exc:  # noqa: BLE001
            caught = exc
        check(f"{label}：抛出原 ConnectionResetError 而非 ValueError",
              type(caught).__name__, "ConnectionResetError")
        check(f"{label}：只调用了第 1 次，未把 <= 0 传给 fn", seen, [2.0])

    print("\n[sleep 略微过冲但仍有正剩余：第 2 次收到正超时并成功]")
    t2 = [0.0]
    seen2: list[float] = []

    def fn2(timeout_s: float):
        seen2.append(timeout_s)
        with socket.socket() as sock:
            sock.settimeout(timeout_s)
        if len(seen2) == 1:
            t2[0] += 1.0
            raise TimeoutError("first try timed out")
        return "ok"

    def sleep_slight(s):
        t2[0] += s + 0.25   # leaves 2.0 - 1.0 - 0.5 - 0.25 = 0.25 s

    out = netretry.call(fn2, "读测试", 2.0, detail="https://x.invalid",
                        clock=lambda: t2[0], sleep=sleep_slight)
    check("第 2 次成功返回", out, "ok")
    check("第 2 次拿到的仍是严格正数超时", (len(seen2), seen2[0], round(seen2[1], 4)), (2, 2.0, 0.25))


if __name__ == "__main__":
    sys.exit(run_parts([_part_stop_push_slow_network, _part_netretry_budget_overshoot,
                        _part_stop_post_budget, _part_preupdate_final_alert]))
