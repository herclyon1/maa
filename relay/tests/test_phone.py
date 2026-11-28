"""Phone remote state, commands, heartbeat, resources, runtime snapshot, and inbox polling."""
from __future__ import annotations

# ruff: noqa: PLC0415
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, require, run_parts, tmpdir

_SHARED = (check, fails, fx_dir, require, tmpdir)
# relay/ first for every part, as each part used to put it (run_parts restores sys.path after one)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _stub_win32(*names: str) -> None:
    """Stand-ins for the Windows-only modules the relay imports (pywin32, wmi, ...) on the Mac:
    any attribute of one is a callable returning another stand-in. setdefault: a module already
    in sys.modules stays; run_parts drops what a part added once the part is over."""
    import types

    class _Any:
        def __init__(self, *a, **k): pass
        def __call__(self, *a, **k): return _Any()
        def __getattr__(self, _): return _Any()

    class _Stub(types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return _Any

    for name in names:
        sys.modules.setdefault(name, _Stub(name))


class _Eng:
    def __init__(self, busy):
        self.busy = busy

    def scripts_running(self):
        return self.busy


class _Notes:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", **kw):
        self.sent.append((title, body))
        return False


def _task_create_in_problems(body) -> list:
    """Why `body` would not pass AUTO-MAS's /api/dispatch/start model, [] when it would.

    TaskCreateIn (app/api/dispatch.py) and TaskSelectionNode (app/models/schema.py), upstream dev
    5daeb977 and the machine's 002d2cac, read 2026-11-17: no keys beyond mode / tasks; mode one of
    TaskMode (AutoProxy, ScriptConfig, ScriptView); tasks exactly one node, at index 0; a node only
    uid (a string, required), params (an object), children (indices 0..n-1 without gaps)."""
    if not isinstance(body, dict):
        return ["not an object"]
    out = []
    if set(body) != {"mode", "tasks"}:
        out.append(f"keys {sorted(body)}")
    if body.get("mode") not in ("AutoProxy", "ScriptConfig", "ScriptView"):
        out.append(f"mode {body.get('mode')!r}")

    def nodes(where, given):
        if not isinstance(given, dict) or [str(k) for k in given] != [str(i) for i in range(len(given))]:
            return [f"{where}: indices {given!r}"]
        got = []
        for k, n in given.items():
            if not isinstance(n, dict) or not isinstance(n.get("uid"), str):
                got.append(f"{where}[{k}]: no uid")
                continue
            if set(n) - {"uid", "params", "children"}:
                got.append(f"{where}[{k}]: keys {sorted(n)}")
            if not isinstance(n.get("params", {}), dict):
                got.append(f"{where}[{k}]: params")
            got += nodes(f"{where}[{k}].children", n.get("children", {}))
        return got
    tasks = body.get("tasks")
    if not isinstance(tasks, dict) or len(tasks) != 1:
        out.append("tasks must hold exactly one node")
    else:
        out += nodes("tasks", tasks)
    return out


def _raises(fn) -> bool:
    """True when `fn()` raises."""
    try:
        fn()
    except Exception:  # noqa: BLE001 - any refusal counts
        return True
    return False


def _part_phone_main():
    """手机通道：PIN 对不上、太老的指令、状态和指令别混。"""
    import json
    import time

    from ark_relay.features.phone import MAX_AGE, pack, unpack

    PIN = "8964"

    def main() -> int:
        raw = pack(PIN, {"action": "skip_shutdown"})
        msg = unpack(PIN, raw)
        check("自己发自己收", msg and msg["body"], {"action": "skip_shutdown"})
        check("带上类型", msg and msg["kind"], "cmd")

        check("PIN 不对，丢弃", unpack("1234", raw), None)
        check("没有 PIN 字段，丢弃", unpack(PIN, '{"kind":"cmd","body":{}}'), None)
        check("根本不是 JSON，丢弃", unpack(PIN, "hello"), None)
        check("是 JSON 但不是对象，丢弃", unpack(PIN, "[1,2,3]"), None)

        def stamped(age_s):
            d = json.loads(raw)
            d["ts"] = int(time.time()) - age_s
            return json.dumps(d, ensure_ascii=False)

        check("超过 24 小时的指令，丢弃", unpack(PIN, stamped(MAX_AGE + 60)), None)
        check("等了 11 小时还算数（机器一天只开两趟）",
              bool(unpack(PIN, stamped(11 * 3600))), True)
        check("时间戳不是整数，丢弃",
              unpack(PIN, json.dumps({**json.loads(raw), "ts": "刚刚"})), None)

        st = unpack(PIN, pack(PIN, {"stage": "1-7"}, kind="state"))
        check("状态消息的类型是 state，取指令时不会被当指令执行",
              st and st["kind"], "state")

        print("all checks passed" if not fails else "FAILED: " + "; ".join(fails))
        return 0 if not fails else 1

    raise SystemExit(main())


def _part_phone_channel_boot():
    """phone_channel._start_phone_channel: the one state WARNING says why, a missed boot read is read again.
    """
    import logging
    import time
    import types
    from datetime import datetime, timezone

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                 "win32con", "win32file", "servicemanager", "win32process",
                 "win32security", "win32ts", "win32profile", "wmi", "pythoncom",
                 "win32com", "win32com.client")

    import boot_stages
    from ark_relay.features import phone as phone_channel
    from ark_relay.features import phone

    class Logs(logging.Handler):
        def __init__(self):
            super().__init__()
            self.recs: list[tuple[int, str]] = []

        def emit(self, record):
            self.recs.append((record.levelno, record.getMessage()))

    WHY = "腾讯云 COS 没存上（回 403），ntfy 也没发出去（ntfy 回 502（试了 2 次））"
    boxes: list = []

    class FakeBox:
        def __init__(self, topic, pin, state_dir, cos=None):
            self.topic, self.cos, self.enabled = topic, cos, True
            self.quota = phone.Quota(state_dir)
            self.last_error = WHY
            self.listened: dict = {}
            boxes.append(self)

        def publish(self, body):
            return False

        def fetch(self):
            return []

        def listen(self, on_cmd, stop, **kw):
            self.listened = {"on_cmd": on_cmd, **kw}

    class FakeHb:
        def __init__(self, *a, **k):
            pass

        def loop(self, stop):
            return None

        def watch(self):
            pass

    ran: list = []

    def fake_make_phone_cmd(*a, **k):
        def run(body):
            ran.append(body)
        run.drain = lambda: None
        return run

    saved = (phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas,
             phone_channel._make_phone_cmd)
    phone.Mailbox, phone.Heartbeat = FakeBox, FakeHb
    phone_channel._make_phone_cmd = fake_make_phone_cmd
    phone.state_payload = lambda cfg, state_dir: {"at": 1}
    boot_stages.ensure_automas = lambda *a, **k: True
    logs = Logs()
    log = logging.getLogger("ark.test_phone")
    log.addHandler(logs)
    log.setLevel(logging.DEBUG)
    log.propagate = False
    try:
        sd = tmpdir()
        cfg = types.SimpleNamespace(phone_topic="topic-abc", phone_pin="8964", state_dir=sd,
                                    cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="")
        svc = types.SimpleNamespace(stop_event=None)
        started = datetime.now(timezone.utc)
        engine = types.SimpleNamespace(scripts_running=lambda: False, _started_at=started)
        notifier = types.SimpleNamespace(send=lambda *a, **k: True)
        phone_channel._start_phone_channel(svc, cfg, engine, notifier, log)
        for _ in range(100):           # the listener thread records its call at once
            if boxes and boxes[0].listened:
                break
            time.sleep(0.01)
        box = boxes[0]

        print("[开机那份状态没送到：一条 WARNING，带原因]")
        warns = [m for lv, m in logs.recs if lv >= logging.WARNING]
        check("一条", len(warns), 1)
        check("……写了是哪一份、为什么", ("（开机）" in (warns or [""])[0], WHY in (warns or [""])[0]), (True, True))

        print("\n[开机读信箱没成：手机通道连上后补读，走开机积压那条路]")
        on_backlog = box.listened.get("on_backlog")
        check("监听线程拿到了 on_backlog", callable(on_backlog), True)
        logs.recs.clear()
        if callable(on_backlog):
            on_backlog([{"action": "estop", "_meta": {"via": "backlog"}}])
        check("补读到的红按钮同样不执行（boot_backlog 的规矩）",
              any("开机不执行" in m for _, m in logs.recs), True)
        check("……and is not run", ran, [])

        print("\n[late backlog: a red button pressed after this process started runs (audit A2)]")
        # The boot read timed out, the phone reached ntfy from another network while a
        # queue ran; the press came back through the late backlog and was dropped.
        logs.recs.clear()
        t0 = started.timestamp()
        if callable(on_backlog):
            on_backlog([{"action": "estop", "_meta": {"via": "backlog", "ntfy_time": int(t0) - 60}},
                        {"action": "estop", "_meta": {"via": "backlog", "ntfy_time": int(t0) + 60}}])
        check("the press made while on is run", [b["_meta"]["ntfy_time"] for b in ran], [int(t0) + 60])
        check("the press made before the start is still dropped",
              sum("开机不执行" in m for _, m in logs.recs), 1)
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ {type(exc).__name__}: {exc}")
        fails.append(type(exc).__name__)
    finally:
        (phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas,
         phone_channel._make_phone_cmd) = saved

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_phone_cmd_gate():
    """The one button that is only ever pressed while a run is going must not be gated."""
    import types

    # service.py imports pywin32 at module scope; stub what is missing so the
    # module-level helpers can be imported on any machine.
    class _Any:
        """Stands in for any pywin32 attribute: callable, subclassable, truthy."""
        def __init__(self, *a, **k): pass
        def __call__(self, *a, **k): return _Any()
        def __getattr__(self, _): return _Any()

    class _Stub(types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return _Any

    for name in ("win32serviceutil", "win32service", "win32event", "win32api",
                 "win32con", "win32file", "servicemanager", "win32process",
                 "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(name, _Stub(name))

    import os
    # cfg_state_dir is None below, so the queue falls back to ARK_STATE_DIR.
    os.environ["ARK_STATE_DIR"] = str(tmpdir())
    import ark_relay.features.commands as C
    import boot_stages
    from ark_relay.features import phone as phone_channel
    from ark_relay.core import texts

    class Log:
        def info(self, *a, **k): pass
        def warning(self, *a, **k): pass
        def exception(self, *a, **k): pass

    class HB:
        def watch(self): pass

    def run(action, busy, applied):
        notes = _Notes()
        real = C.apply_command
        # _make_phone_cmd binds apply_command into its closure, so the module
        # attribute has to be swapped before the closure is built.
        C.apply_command = lambda body: (applied.append(body["action"]), (True, "改好了"))[1]
        try:
            fn = phone_channel._make_phone_cmd(_Eng(busy), notes, Log(), HB(), lambda *_: None)
            fn({"action": action, "confirmed": True})
        finally:
            C.apply_command = real
        return notes

    print("[跑着的时候：改 AUTO-MAS 的设置先排队，不当场改]")
    applied = []
    n = run("set_config", busy=True, applied=applied)
    check("没有真去改", applied, [])
    check("什么也没推（不再叫他「跑完再按一次」）", n.sent, [])
    from ark_relay.features import phone as _ph
    _q = _ph.CmdQueue(os.environ["ARK_STATE_DIR"])
    check("排进了队列", [i["body"]["action"] for i in _q._read()["items"]], ["set_config"])
    _q.path.unlink()

    print("\n[跑着的时候：「下次跑完不关机」必须放行——它只有这时候按才有意义]")
    applied = []
    n = run("skip_shutdown", busy=True, applied=applied)
    check("真的执行了", applied, ["skip_shutdown"])
    check("没有排队", len(_q), 0)

    print("\n[调试模式同理：它写的也是中继自己的状态]")
    applied = []
    run("debug_mode", busy=True, applied=applied)
    check("真的执行了", applied, ["debug_mode"])

    print("\n[没在跑的时候，什么都照常]")
    applied = []
    run("set_config", busy=False, applied=applied)
    check("改设置执行了", applied, ["set_config"])

    print("\n[开机读信箱积压：关机期间按的红按钮/刷新/租约不执行，其余配置指令照常]")
    _recorded = []
    class _Log:
        def warning(self, fmt, *a): _recorded.append(fmt % a)
        def info(self, fmt, *a): pass
    backlog = [{"action": "estop"}, {"action": "skip_shutdown", "on": True}, {"action": "estop"},
               {"action": "refresh"}, {"action": "watch"}]
    kept = phone_channel.boot_backlog(backlog, _Log())
    check("仅实时动作（红按钮/刷新/租约）开机积压全部丢掉，配置指令按原顺序留下",
          [b["action"] for b in kept], ["skip_shutdown"])
    check("红按钮每丢一条记一行 WARNING（refresh/watch 仅记 INFO 不刷群）", len(_recorded), 2)
    check("说清是关机期间按的、开机不执行", "关机期间" in _recorded[0] and "开机不执行" in _recorded[0], True)
    check("空积压照样是空的", phone_channel.boot_backlog([], _Log()), [])
    check("live-only 动作包含 estop / refresh / watch（活着时照旧立刻执行）",
          phone_channel.LIVE_ONLY_ACTIONS, ("estop", "refresh", "watch"))

    print("\n[刷新：一份状态已经答过就不再发（ntfy 每天 250 条，一份状态 4 条）]")
    import time as _time
    from ark_relay.features import phone as _phone
    _pushed = []
    _pusher = _phone.StatePusher(lambda why: _pushed.append(why) or True)
    _real_ensure = boot_stages.ensure_automas
    _ensured = []
    boot_stages.ensure_automas = lambda *a, **k: _ensured.append(1) or True
    try:
        _fn = phone_channel._make_phone_cmd(_Eng(False), _Notes(), Log(), HB(), _pusher)
        _fn({"action": "refresh", "_meta": {"ntfy_time": int(_time.time())}})
        check("第一次刷新照常答一份", _pushed, ["手机请求"])
        _fn({"action": "refresh", "_meta": {"ntfy_time": int(_time.time()) + 4}})
        check("4 秒后补问的那次：刚发的那份答了，不再发", _pushed, ["手机请求"])
        check("没再发也就不用去拉 AUTO-MAS", len(_ensured), 1)
        _fn({"action": "refresh", "_meta": {"ntfy_time": int(_time.time()) - 5 * 3600}})
        check("关机时按的（开机才读到）：开机那份已经答了", _pushed, ["手机请求"])
        _pusher._done -= _phone.REFRESH_ANSWERED_SEC + 5
        _fn({"action": "refresh", "_meta": {"ntfy_time": int(_time.time())}})
        check("隔久了再按：照常答", _pushed, ["手机请求", "手机请求"])
        # A plain push_state (a lambda, no `answered`) still answers every time
        _plain = []
        phone_channel._make_phone_cmd(_Eng(False), _Notes(), Log(), HB(),
                                    lambda why: _plain.append(why))({"action": "refresh"})
        check("普通的 push_state 照旧能用", _plain, ["手机请求"])

        print("\n[开机积压：几条改配置合成一份状态]")
        _pushed.clear()
        real = C.apply_command
        C.apply_command = lambda body: (True, "改好了")
        try:
            _fn = phone_channel._make_phone_cmd(_Eng(False), _Notes(), Log(), HB(), _pusher)
            with _pusher.held():
                for _b in ({"action": "set_config"}, {"action": "skip_shutdown", "on": True},
                           {"action": "refresh", "_meta": {"ntfy_time": 0}}):
                    _fn(_b)
        finally:
            C.apply_command = real
        check("两条改配置 + 一条旧刷新 = 一份状态", _pushed, ["改完配置（2 次合成一次）"])
    finally:
        boot_stages.ensure_automas = _real_ensure

    print("\n[每一个能按的按钮都有中文名字]")
    missing = [a for a in ("set_stage", "set_medicine", "set_wait_time", "toggle_task",
                           "run_now", "skip_today", "debug_mode", "set_config",
                           "set_master", "weekly_boss", "skip_shutdown",
                           "refresh", "watch", "queue", "sanity_plan")
               if texts.action_name(a) == "这条设置"]
    check("没有漏掉的", missing, [])


def _part_phone_cmd_queue():
    """A phone order pressed while a script runs waits for the run to end - it is not dropped."""
    import os
    import time
    import types
    from datetime import datetime, timedelta

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                 "win32con", "win32file", "servicemanager", "win32process",
                 "win32security", "win32ts", "win32profile", "wmi", "pythoncom")

    os.environ.update(ARK_STATE_DIR=str(tmpdir()), SERVERCHAN_KEY="", ARK_LLM_KEY="",
                      WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")

    import ark_relay.features.commands as C
    from ark_relay.features import phone as phone_channel
    from ark_relay.features import modes
    from ark_relay.features import phone
    from ark_relay.core.config import SERVER_TZ

    class Log:
        def __init__(self):
            self.lines = []

        def _rec(self, fmt, *a, **k):
            self.lines.append(fmt % a if a else fmt)

        info = warning = debug = _rec

        def exception(self, fmt, *a, **k):
            self.lines.append("EXC " + (fmt % a if a else fmt))

    class HB:
        def watch(self): pass

    APPLIED: list = []

    def fake_apply(body):
        APPLIED.append(body["action"] + (f":{body['value']}" if "value" in body else ""))
        assert "_meta" not in body, "apply_command must never see _meta"
        return True, f"改好了 {body.get('value', '')}".strip()

    def order(action, mid, sent=None, **kw):
        """An order as phone.stamp hands it over."""
        body = {"action": action, "confirmed": True, **kw}
        body["_meta"] = {"sent": int(time.time()) if sent is None else sent,
                         "ntfy_time": int(time.time()), "ntfy_id": mid, "via": "live"}
        return body

    def make(engine, state_dir, notes=None, pushed=None, log=None):
        """A fresh run_phone_cmd: building it again on the same dir is a relay restart."""
        pusher = phone.StatePusher(lambda why: (pushed.append(why) if pushed is not None else None) or True)
        return phone_channel._make_phone_cmd(engine, notes or _Notes(), log or Log(), HB(), pusher, state_dir)

    REAL_APPLY = C.apply_command
    C.apply_command = fake_apply      # bound into the closure when _make_phone_cmd runs

    print("[跑着的时候：改设置落盘排队，不当场改，什么都不推]")
    d = tmpdir()
    eng = _Eng(busy=True)
    notes, pushed, lg = _Notes(), [], Log()
    fn = make(eng, d, notes, pushed, lg)
    APPLIED.clear()
    fn(order("set_config", "m1", value="1-7"))
    fn(order("skip_today", "m2", queue="晚班", day="2026-10-05"))
    fn(order("toggle_task", "m3", name="基建", on=True))
    check("一条也没执行", APPLIED, [])
    check("群 / Server酱 什么都没推", notes.sent, [])
    rq = modes.receipts(d)
    check("每条一张「排队中」回执（D207）", [(r["action"], r["ok"], r.get("queued")) for r in rq],
          [("set_config", True, True), ("skip_today", True, True), ("toggle_task", True, True)])
    check("排队回执的话", {r["text"] for r in rq}, {"排队中，这一趟跑完执行"})
    check("排队回执带发出时间（App 按它对上是哪一次按的）", all("sent" in r for r in rq), True)
    check("每次排队推一次状态，App 马上看到", pushed, ["指令排队"] * 3)
    q = phone.CmdQueue(d)
    check("三条按到达顺序落在盘上", [i["body"]["action"] for i in q._read()["items"]],
          ["set_config", "skip_today", "toggle_task"])
    check("落盘的带着 _meta（回执要 sent，去重要 id）",
          q._read()["items"][0]["body"]["_meta"]["ntfy_id"], "m1")
    check("日志说了排队", any("排队" in x for x in lg.lines), True)

    print("\n[同一条消息 id 只排一次]")
    fn(order("set_config", "m1", value="1-7"))
    check("还是三条", len(q), 3)
    check("同一条消息再到不再写排队回执", len(modes.receipts(d)), 3)

    print("\n[还在跑时到了 tick：不动]")
    check("drain 一条没跑", fn.drain(), 0)
    check("还是三条", len(q), 3)

    print("\n[中继重启：队列还在，跑完后按顺序执行]")
    eng2 = _Eng(busy=False)
    notes2, pushed2 = _Notes(), []
    fn2 = make(eng2, d, notes2, pushed2)
    APPLIED.clear()
    check("跑了三条", fn2.drain(), 3)
    check("按到达顺序走同一个 apply_command", APPLIED, ["set_config:1-7", "skip_today", "toggle_task"])
    rc = [r for r in modes.receipts(d) if not r.get("queued")]
    check("每条一张最终回执", [(r["action"], r["ok"]) for r in rc],
          [("set_config", True), ("skip_today", True), ("toggle_task", True)])
    check("最终回执不带 queued", any("queued" in r for r in rc), False)
    check("最终回执排在排队回执后面", [r.get("queued", False) for r in modes.receipts(d)],
          [True, True, True, False, False, False])
    check("回执带发出时间", all("sent" in r for r in rc), True)
    check("三条合成一份状态", pushed2, ["改完配置（3 次合成一次）"])
    check("群 / Server酱 什么都没推", notes2.sent, [])
    check("队列空了", len(q), 0)

    print("\n[执行过的 id 再来一次：不再排、不再跑]")
    eng2.busy = True
    APPLIED.clear()
    fn2(order("set_config", "m1", value="1-7"))
    check("没排进去", len(q), 0)
    eng2.busy = False
    fn2.drain()
    check("没再执行", APPLIED, [])

    print("\n[过期：发出超过 24 小时才轮到它——不执行，回执写明]")
    d3 = tmpdir()
    eng3 = _Eng(busy=True)
    fn3 = make(eng3, d3)
    old = int(time.time()) - phone.MAX_AGE - 60
    fn3(order("set_config", "x1", sent=old, value="TO-5"))
    eng3.busy = False
    APPLIED.clear()
    fn3.drain()
    check("没执行", APPLIED, [])
    rc3 = [r for r in modes.receipts(d3) if not r.get("queued")]   # after its 「排队中」 one
    check("一张失败回执", [(r["action"], r["ok"]) for r in rc3], [("set_config", False)])
    check("回执用人话说过期了", "过期没执行" in rc3[0]["text"] and "24 小时" in rc3[0]["text"], True)

    print("\n[skip_today 指定的那天已过：走它自己原有的过期判断，失败回执]")
    C.apply_command = REAL_APPLY            # the real one: its own `day` check decides
    d4 = tmpdir()
    os.environ["ARK_STATE_DIR"] = str(d4)
    eng4 = _Eng(busy=True)
    fn4 = make(eng4, d4)
    yesterday = (datetime.now(tz=SERVER_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
    fn4(order("skip_today", "y1", queue="晚班", day=yesterday))
    eng4.busy = False
    fn4.drain()
    rc4 = [r for r in modes.receipts(d4) if not r.get("queued")]
    check("一张失败回执", [(r["action"], r["ok"]) for r in rc4], [("skip_today", False)])
    check("说的是那天已过", "过期" in rc4[0]["text"], True)
    check("没跳过任何队列", list(modes.skipped_today_all(d4)), [])
    C.apply_command = fake_apply

    print("\n[跑着的时候：下次跑完不关机 / 调试模式照旧当场执行]")
    d5 = tmpdir()
    eng5 = _Eng(busy=True)
    fn5 = make(eng5, d5)
    APPLIED.clear()
    fn5(order("skip_shutdown", "s1", on=True))
    fn5(order("debug_mode", "s2"))
    check("两条都当场执行了", APPLIED, ["skip_shutdown", "debug_mode"])
    check("没有排队", len(phone.CmdQueue(d5)), 0)

    print("\n[没在跑但前面还有排着的：新来的排在后面，一起按顺序跑]")
    d6 = tmpdir()
    eng6 = _Eng(busy=True)
    fn6 = make(eng6, d6)
    APPLIED.clear()
    fn6(order("set_config", "a1", value="A"))
    eng6.busy = False
    # Scripts stopped but no tick has drained yet; a new order arrives first.
    fn6(order("set_config", "a2", value="B"))
    check("先 A 后 B", APPLIED, ["set_config:A", "set_config:B"])
    check("队列空了", len(phone.CmdQueue(d6)), 0)

    print("\n[跑到一半又开跑：剩下的继续等]")
    d7 = tmpdir()
    eng7 = _Eng(busy=True)
    fn7 = make(eng7, d7)
    for i in range(3):
        fn7(order("set_config", f"b{i}", value=str(i)))
    APPLIED.clear()
    def _apply_then_busy(body):
        out = fake_apply(body)
        eng7.busy = True          # a queue started right after the first order
        return out

    eng7.busy = False
    C.apply_command = _apply_then_busy
    fn7 = make(eng7, d7)
    fn7.drain()
    C.apply_command = fake_apply
    check("只跑了第一条", APPLIED, ["set_config:0"])
    check("剩两条还在盘上", len(phone.CmdQueue(d7)), 2)

    print("\n[Engine.tick：先跑排队的手机指令，再做模式和关机判断]")
    from ark_relay.core import engine as engmod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State

    cfg = Config()
    cfg.state_dir = tmpdir()
    E = engmod.Engine(cfg, source=types.SimpleNamespace(fetch=lambda seen: []),
                      state=State(cfg.state_dir), notifier=_Notes())
    E._scripts_running = lambda: False
    calls = []
    STEPS = ("_echo_farm_deadline", "_run_watch", "_flush_pending",
             "_weekly_gates", "_monthcard_notice", "_check_missed_runs",
             "_maybe_interim_report", "_maybe_deferred_update", "_maybe_daily_report")
    for name in STEPS:
        setattr(E, name, lambda *a, **k: None)
    E._observe_modes = lambda: calls.append("modes")

    # The real drain, wired the way boot_stages wires it.
    d8 = tmpdir()
    eng8 = _Eng(busy=True)
    fn8 = make(eng8, d8)
    fn8(order("set_config", "r1", value="1-7"))
    eng8.busy = False
    E._phone_drain = lambda: calls.append("drain:" + str(fn8.drain()))
    seen_at_shutdown = []
    E._maybe_shutdown = lambda *a, **k: (calls.append("shutdown"), seen_at_shutdown.append(list(APPLIED)))
    APPLIED.clear()
    E.tick()
    check("顺序：排队指令 → 模式 → 关机判断", calls, ["drain:1", "modes", "shutdown"])
    check("关机判断时那条设置已经改了", seen_at_shutdown, [["set_config:1-7"]])

    print("\n[跑着的时候按「现在跑」/「开始刷声骸」：不排队，当场回「这时正在跑」，不推群]")
    d10 = tmpdir()
    eng10 = _Eng(busy=True)
    notes10, pushed10, lg10 = _Notes(), [], Log()
    fn10 = make(eng10, d10, notes10, pushed10, lg10)
    APPLIED.clear()
    fn10(order("run_now", "n1", queue="早班"))
    fn10(order("echo_farm", "n2", boss=3, until="08:30"))
    check("一条也没执行", APPLIED, [])
    check("没排队", len(phone.CmdQueue(d10)), 0)
    rc10 = modes.receipts(d10)
    check("两张失败回执", [(r["action"], r["ok"]) for r in rc10], [("run_now", False), ("echo_farm", False)])
    check("「现在跑」的回执：这时正在跑，这一趟就是",
          rc10[0]["text"], "「现在就跑一趟」没执行：这时正在跑，这一趟就是")
    check("「开始刷声骸」的回执说跑完不会接着开", "跑完不会接着开" in rc10[1]["text"], True)
    check("群 / Server酱 什么都没推", notes10.sent, [])
    check("推了状态，页面看得到回执", len(pushed10) >= 1, True)
    eng10.busy = False
    check("跑完了也不会再补一趟", (fn10.drain(), APPLIED), (0, []))

    print("\n[没在跑、前面还有排着的设置：先改设置，再当场跑「现在跑」]")
    d11 = tmpdir()
    eng11 = _Eng(busy=True)
    fn11 = make(eng11, d11)
    APPLIED.clear()
    fn11(order("set_config", "p1", value="1-7"))
    eng11.busy = False
    fn11(order("run_now", "p2", queue="早班"))
    check("先设置后开跑", APPLIED, ["set_config:1-7", "run_now"])
    check("队列空了", len(phone.CmdQueue(d11)), 0)

    print("\n[盘上留着一条旧的「现在跑」（规则改之前排的）：跑完时不执行，回执说明]")
    d12 = tmpdir()
    phone.CmdQueue(d12).add(order("run_now", "q1", queue="早班"))
    fn12 = make(_Eng(busy=False), d12)
    APPLIED.clear()
    check("算处理了一条", fn12.drain(), 1)
    check("没开跑", APPLIED, [])
    check("失败回执", [(r["action"], r["ok"]) for r in modes.receipts(d12)], [("run_now", False)])

    print("\n[执行了指令就让「有没有在跑」的三秒缓存作废，同一轮的关机判断重新问]")
    d13 = tmpdir()
    eng13 = _Eng(busy=True)
    fn13 = make(eng13, d13)
    fn13(order("set_config", "c1", value="1-7"))
    eng13.busy = False
    engmod._SCRIPTS_CACHE.update(at=time.monotonic(), val=False)
    fn13.drain()
    check("排队的执行后缓存作废", engmod._SCRIPTS_CACHE["at"] < 0, True)
    engmod._SCRIPTS_CACHE.update(at=time.monotonic(), val=False)
    fn13(order("set_config", "c2", value="1-8"))
    check("当场执行的也一样", engmod._SCRIPTS_CACHE["at"] < 0, True)

    print("\n[排队那段炸了，也不许带走整轮]")
    calls.clear()
    E._phone_drain = lambda: (_ for _ in ()).throw(RuntimeError("队列文件读坏了"))
    try:
        E.tick()
        check("tick 没把异常抛出去", True, True)
    except Exception as exc:  # noqa: BLE001
        check(f"tick 没把异常抛出去（抛了 {exc}）", False, True)
    check("后面照样到了关机判断", calls, ["modes", "shutdown"])

    print("\n[没接手机通道（单测 / 没配 topic）：tick 照旧]")
    calls.clear()
    E._phone_drain = None
    E.tick()
    check("照旧", calls, ["modes", "shutdown"])

    print("\n[坏掉的队列文件：当空的，不抛]")
    d9 = tmpdir()
    (d9 / phone.CMD_QUEUE_FILE).write_text("{坏的", encoding="utf-8")
    check("读成空", len(phone.CmdQueue(d9)), 0)
    check("还能接着排", phone.CmdQueue(d9).add(order("set_config", "z1", value="1")), phone.QUEUED)
    check("排进去了", len(phone.CmdQueue(d9)), 1)

    print("\n[D207：排着的时候同一条（action + 内容一样）又按一次：不重复排，这次也有排队回执]")
    d14 = tmpdir()
    eng14 = _Eng(busy=True)
    pushed14 = []
    fn14 = make(eng14, d14, pushed=pushed14)
    t0 = int(time.time()) - 600
    fn14(order("set_config", "e1", sent=t0, value="1-7"))
    fn14(order("set_config", "e2", sent=t0 + 300, value="1-7"))
    q14 = phone.CmdQueue(d14)
    check("只排了一条", len(q14), 1)
    rq14 = modes.receipts(d14)
    check("两次按各有一张排队回执", [(r.get("queued"), r["sent"]) for r in rq14],
          [(True, datetime.fromtimestamp(t0, tz=SERVER_TZ).strftime("%m-%d %H:%M")),
           (True, datetime.fromtimestamp(t0 + 300, tz=SERVER_TZ).strftime("%m-%d %H:%M"))])
    check("两次都推了状态", pushed14, ["指令排队", "指令排队"])
    fn14(order("set_config", "e3", value="TO-5"))
    check("内容不同的另排一条", len(q14), 2)
    eng14.busy = False
    APPLIED.clear()
    fn14.drain()
    check("执行两条，同一条只执行一次", APPLIED, ["set_config:1-7", "set_config:TO-5"])
    fin14 = [r for r in modes.receipts(d14) if not r.get("queued")]
    check("最终回执两张、都不带 queued", [(r["action"], r["ok"], "queued" in r) for r in fin14],
          [("set_config", True, False), ("set_config", True, False)])
    check("第一张最终回执带最后一次按的发出时间（两次按都对得上）", fin14[0]["sent"],
          datetime.fromtimestamp(t0 + 300, tz=SERVER_TZ).strftime("%m-%d %H:%M"))
    eng14.busy = True
    APPLIED.clear()
    fn14(order("set_config", "e2", sent=t0 + 300, value="1-7"))
    eng14.busy = False
    fn14.drain()
    check("折进去的那次按，消息再到也不再执行", APPLIED, [])

    print("\n[D207：只和同一动作最近排着的那条比：开 → 关 → 开 最后是开]")
    d15 = tmpdir()
    fn15 = make(_Eng(busy=True), d15)
    fn15(order("toggle_task", "f1", name="基建", on=True))
    fn15(order("toggle_task", "f2", name="基建", on=False))
    fn15(order("toggle_task", "f3", name="基建", on=True))
    check("三条都排上", [i["body"]["on"] for i in phone.CmdQueue(d15)._read()["items"]], [True, False, True])
    fn15(order("toggle_task", "f4", name="基建", on=True))
    check("紧接着又按一次开：不再排", len(phone.CmdQueue(d15)), 3)

    print("\n[D207：没在跑、前面有排着的：直接执行，不写排队回执]")
    d16 = tmpdir()
    eng16 = _Eng(busy=True)
    fn16 = make(eng16, d16)
    fn16(order("set_config", "g1", value="A"))
    eng16.busy = False
    fn16(order("set_config", "g2", value="B"))
    check("只有第一条有排队回执", [(r.get("queued", False), r["text"][:3]) for r in modes.receipts(d16)],
          [(True, "排队中"), (False, "改好了"), (False, "改好了")])

    print("\n[D207：排队回执原样进推给 App 的状态（relay.最近指令），queued 跟着出去]")
    from ark_relay.core import plan as _plan
    from ark_relay.features import snapshot as _snap
    _saved = (_snap.read, _plan.next_plan)
    _snap.read, _plan.next_plan = (lambda: {}), (lambda automas_dir: "")
    try:
        st = phone.state_payload(types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()),
                                                       okww_dir=str(tmpdir())), d14)
    finally:
        _snap.read, _plan.next_plan = _saved
    recent = st["relay"]["最近指令"]
    check("状态里的回执和盘上一样", recent, modes.receipts(d14))
    check("排队回执带 queued: true 出去", [r.get("queued") for r in recent if r.get("queued")], [True, True, True])


def _part_phone_drained_failure_pushed():
    """A phone order that waited for the run and then failed goes to the group too."""
    import os
    import time

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                  "win32con", "win32file", "servicemanager", "win32process",
                  "win32security", "win32ts", "win32profile", "wmi", "pythoncom")

    os.environ.update(ARK_STATE_DIR=str(tmpdir()), SERVERCHAN_KEY="", ARK_LLM_KEY="",
                      WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")

    import ark_relay.features.commands as C
    from ark_relay.features import phone as phone_channel
    from ark_relay.features import modes
    from ark_relay.features import phone
    from ark_relay.core import texts
    from ark_relay.core.notify import route_of

    class Notes:
        def __init__(self):
            self.sent = []

        def send(self, title, body="", alert=False, **kw):
            self.sent.append((title, body, alert))
            return []

    class Log:
        def _rec(self, *a, **k):
            pass

        info = warning = debug = exception = _rec

    class HB:
        def watch(self):
            pass

    def order(action, mid, **kw):
        body = {"action": action, "confirmed": True, **kw}
        body["_meta"] = {"sent": int(time.time()), "ntfy_time": int(time.time()), "ntfy_id": mid, "via": "live"}
        return body

    real = C.apply_command
    C.apply_command = lambda body: ((False, "刷取关卡：找不到 TO-9") if body.get("value") == "TO-9"
                                    else (True, f"刷取关卡：{body.get('value')}"))
    try:
        d = tmpdir()
        eng, notes = _Eng(True), Notes()
        fn = phone_channel._make_phone_cmd(eng, notes, Log(), HB(), phone.StatePusher(lambda why: True), d)
        fn(order("set_config", "m1", value="TO-9"))
        fn(order("set_config", "m2", value="1-7"))
        print("[跑着的时候：排队，什么都不推]")
        check("没推", notes.sent, [])
        eng.busy = False
        fn.drain()
        print("\n[跑完执行：没改成的那条进群，改成的那条不推]")
        check("推了一条「配置没改成」", [t for t, _b, _a in notes.sent], [texts.CONFIG_FAILED])
        check("带 alert=True，走群", [(a, route_of(t, alert=a)) for t, _b, a in notes.sent], [(True, "group")])
        check("正文是那条指令自己的回答", [b for _t, b, _a in notes.sent], ["刷取关卡：找不到 TO-9"])
        check("两张最终回执照旧", [(r["action"], r["ok"]) for r in modes.receipts(d) if not r.get("queued")],
              [("set_config", False), ("set_config", True)])
    finally:
        C.apply_command = real

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_phone_gzip():
    """状态包超限时压缩，而不是砍字段。"""
    import json, time

    from ark_relay.features import phone

    PIN = "8964"
    BODY = {"options": {f"键{i}": ["候选甲", "候选乙", "候选丙"] for i in range(60)},
            "plan": "明日安排" * 30, "at": 1}

    print("\n[往返]")
    # 断言只印真假——BODY 有六十个键，整份印出来把日志淹了
    check("明文解得回来",
          phone.unpack(PIN, phone.pack(PIN, BODY, "state"))["body"] == BODY, True)
    check("压缩解得回来",
          phone.unpack(PIN, phone.pack(PIN, BODY, "state", gz=True))["body"] == BODY, True)

    print("\n[压缩确实更小]")
    plain = len(phone.pack(PIN, BODY, "state").encode())
    gz = len(phone.pack(PIN, BODY, "state", gz=True).encode())
    check("压完不到明文一半", gz * 2 < plain, True)
    print(f"       明文 {plain} 字节 → 压缩 {gz} 字节")

    print("\n[坏包不许当好包]")
    bad = json.dumps({"v": 1, "kind": "state", "pin": PIN,
                      "ts": int(time.time()), "gz": "这不是 base64"})
    check("解不开就丢弃", phone.unpack(PIN, bad), None)
    check("PIN 不对照旧拒", phone.unpack("0000", phone.pack(PIN, BODY, "state", gz=True)), None)

    print("\n[发的那头：不超限就别压]")
    small = phone.pack(PIN, {"at": 1}, "state").encode()
    check("小包保持明文（body 在、gz 不在）",
          ("body" in json.loads(small)) and ("gz" not in json.loads(small)), True)


def _part_phone_order_failed_pushed():
    """A phone order that did not take is an error, so it goes to the group (2026-10-06)."""
    import logging

    import types

    class _Any:
        """Stands in for any pywin32 attribute (boot_stages pulls in service helpers)."""
        def __init__(self, *a, **k): pass
        def __call__(self, *a, **k): return _Any()
        def __getattr__(self, _): return _Any()

    class _Stub(types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return _Any

    for _name in ("win32serviceutil", "win32service", "win32event", "win32api",
                  "win32con", "win32file", "servicemanager", "win32process",
                  "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(_name, _Stub(_name))

    import os
    os.environ["ARK_STATE_DIR"] = str(tmpdir())
    from ark_relay.features import phone as phone_channel
    from ark_relay.core import texts
    from ark_relay.core.notify import route_of

    class FakeNotifier:
        def __init__(self):
            self.sent = []

        def send(self, title, body, alert=False, **kw):
            self.sent.append((title, body, alert))
            return []

    def run(ok):
        n = FakeNotifier()
        phone_channel._phone_execute(lambda body: (ok, "刷取关卡：找不到 TO-9" if not ok else "刷取关卡：TO-5"),
                                   n, logging.getLogger("ark.test_phone"), lambda *a, **k: None, lambda *a, **k: None,
                                   {"action": "set_stage"}, "set_stage", None, True)
        return n.sent

    print("[手机指令没改成：进群]")
    bad = run(False)
    check("推了一条「配置没改成」", [t for t, _, _ in bad], [texts.CONFIG_FAILED])
    check("带 alert=True", [a for _, _, a in bad], [True])
    check("走群", route_of(texts.CONFIG_FAILED, alert=bad[0][2]) if bad else None, "group")
    print("[改成了：只是回执，不进群]")
    good = run(True)
    check("推的是「配置已修改」", [t for t, _, _ in good], [texts.CONFIG_CHANGED])
    check("不带 alert", [a for _, _, a in good], [False])


def _part_phone_quiet():  # noqa: C901
    """The phone channel says WARNING only when something is wrong (2026-10-06)."""
    import io
    import json
    import logging
    import os
    import tempfile
    import time
    import types
    import urllib.error
    import urllib.request

    from ark_relay.features import errwatch
    from ark_relay.features import phone
    from ark_relay.core import texts
    from ark_relay.features import phone as phone_cos_store, phone as phone_heartbeat, phone as phone_mailbox, phone as phone_quota
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core import notify as netretry
    from ark_relay.features.evidence import Cos
    from datetime import datetime

    netretry._sleep = lambda s: None
    DOWN = netretry.ATTEMPTS

    PIN = "8964"
    TOPIC = "topic-abc"
    COS = Cos("AKIDtest", "secret", "ark-evidence-1", "ap-shanghai")

    def section(title, fn):
        """Run one block; an exception (old code without the new names) is a failure, not an abort."""
        print(f"\n[{title}]")
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ {title}: {type(exc).__name__}: {exc}")
            fails.append(title)

    class FakeResp:
        def __init__(self, body: bytes = b"", status: int = 200):
            self.status = status
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(io.BytesIO(self._body))

        def read(self):
            return self._body

        def close(self):
            pass

    class FakeNet:
        """Records every request (url, method, body); canned answers in order, then 200."""

        def __init__(self, *answers):
            self.sent: list[tuple[str, str, bytes]] = []
            self.queue = list(answers)

        def urlopen(self, req, timeout=None):
            self.sent.append((req.full_url, req.get_method(), req.data or b""))
            if not self.queue:
                return FakeResp()
            nxt = self.queue.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        def posts(self):
            return [(u, b) for u, m, b in self.sent if m == "POST"]

    def use(net):
        fake_urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=net.urlopen),
            error=urllib.error)
        # phone.py's network code lives in these sibling modules; each reads its own urllib.
        for m in (phone_quota, phone_cos_store, phone_mailbox, phone_heartbeat):
            m.urllib = fake_urllib

    class Logs(logging.Handler):
        def __init__(self):
            super().__init__()
            self.recs: list[tuple[int, str]] = []

        def emit(self, record):
            self.recs.append((record.levelno, record.getMessage()))

        def warnings(self):
            return [m for lv, m in self.recs if lv >= logging.WARNING]

        def infos(self, word):
            return [m for lv, m in self.recs if lv == logging.INFO and word in m]

        def clear(self):
            self.recs.clear()

    class Pushes:
        def __init__(self):
            self.sent = []

        def send(self, title, body, **k):
            self.sent.append((title, body))
            return []

    STATE = Path(tempfile.mkdtemp(prefix="phone-quiet-"))
    PUSHES = Pushes()
    WATCH = errwatch.ErrorKindAlert(PUSHES, state_dir=STATE, known={}, pace=0, retry=(0.05,))

    def pushed(want=0, secs=3.0):
        """What errwatch pushed to the group from the phone logger's records so far."""
        end = time.time() + secs
        while time.time() < end and (WATCH.pending() or len(PUSHES.sent) < want):
            time.sleep(0.02)
        time.sleep(0.1)
        return [b for _, b in PUSHES.sent]

    def settled(secs=10.0):
        """The group's push count once errwatch's queue is empty: the baseline a block
    counts its own pushes from. errwatch pushes on its own thread, so the plain
    WARNINGs an earlier block logged (the 42908 quota line, pushed as it should be)
    can still be queued when the next block starts; under load (8 tests at once in
    the deploy) they landed after a bare len(PUSHES.sent) and were counted as this
    block's push (10-07: 「得到 (1, [], 1, True)」)."""
        WATCH.drain(timeout=secs)
        left = WATCH.pending()
        if left:
            raise AssertionError(f"errwatch still holds {len(left)} push(es) after {secs:.0f} s")
        return len(PUSHES.sent)

    def daily():
        return errwatch.daily_section(STATE, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))

    def warned_ok(word):
        """One plain WARNING containing `word`, plain first line, pushed straight to group (never daily-only)."""
        rec = [m for m in logs.warnings() if word in m]
        first = rec[0].splitlines()[0] if rec else ""
        settled()
        rows = errwatch.day_faults(STATE, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
        row = next((r for r in rows if r.get("line") == first[:200]), {}) if rec else {}
        return (len(rec), texts.plain(first), int(row.get("pushed") or 0) >= 1, bool(row.get("recovered")))

    logs = Logs()
    phone.log.addHandler(logs)
    phone.log.addHandler(WATCH)
    phone.log.setLevel(logging.DEBUG)
    phone.log.propagate = False
    # The COS retry logs on its own logger (netretry.call).
    netretry._log_netretry.addHandler(logs)
    netretry._log_netretry.addHandler(WATCH)
    netretry._log_netretry.setLevel(logging.DEBUG)
    netretry._log_netretry.propagate = False

    def ntfy_error(http: int, code: int = 0, text: str = "", headers=None):
        body = json.dumps({"code": code, "http": http, "error": text}).encode() if code else b""
        return urllib.error.HTTPError("https://ntfy.sh/x", http, "err", headers or {}, io.BytesIO(body))

    def quota_full():
        return ntfy_error(429, 42908, "limit reached: daily message quota reached")

    def mailbox(cos=None, state_dir=None):
        mb = phone.Mailbox(TOPIC, PIN, state_dir or tmpdir(), cos=cos)
        mb.RETRY_AFTER = 1
        mb.slept = []
        mb._sleep = mb.slept.append
        return mb

    BIG = {"at": 1, "options": {"x": __import__("base64").b64encode(os.urandom(9600)).decode()}}

    def a_quota_once():
        logs.clear()
        d = tmpdir()
        mb = mailbox(state_dir=d)
        net = FakeNet(quota_full())
        use(net)
        check("ntfy 回 42908：这份状态没发出去", mb.publish({"at": 1}), False)
        check("……记一条 WARNING，说额度用完了",
              [("额度用完" in m) for m in logs.warnings()], [True])
        mb.publish({"at": 2})
        mb.publish({"at": 3})
        check("之后的状态不再去撞 ntfy（一个请求都不多发）", len(net.sent), 1)
        check("……也不再多记 WARNING（10-02 晚 ×47 + ×14）", len(logs.warnings()), 1)
        beats = []
        hb = phone.Heartbeat(TOPIC, d, post=lambda p, t: beats.append(t))
        hb.beat()
        hb.bye()
        check("同一天：心跳和 bye 都不发（10-02 23:29:36 重启时的 bye 又报了一次）", beats, [])
        check("……还是只有那一条 WARNING", len(logs.warnings()), 1)
        logs.clear()
        d2 = tmpdir()
        raw = phone.Heartbeat(TOPIC, d2, account=lambda: {})
        raw.url = "https://ntfy.sh/x-hb"
        use(FakeNet(quota_full()))
        raw.beat()
        use(FakeNet())
        mailbox(state_dir=d2).publish({"at": 1})
        check("心跳先撞到 42908、状态后到：一天一共一条 WARNING", len(logs.warnings()), 1)

    def b_cos_is_delivered():
        logs.clear()
        mb = mailbox(cos=COS)
        net = FakeNet(FakeResp(), TimeoutError("The read operation timed out"),
                      TimeoutError("The read operation timed out"))
        use(net)
        check("COS 存上了、ntfy 通知超时两次：手机读得到，算送到了", mb.publish(BIG), True)
        check("……主通道异常直推群（绝不标只进日报）",
              warned_ok("没发到手机信箱，状态已存到腾讯云"), (1, [], True, False))
        check("……技术日志标已报群、绝不标自己好了只进日报",
              "状态的通知没发到手机信箱" in daily() and "自己好了，只进日报" not in daily(), True)
        logs.clear()
        mb = mailbox(cos=COS)
        use(FakeNet(*[urllib.error.HTTPError("https://cos", 503, "busy", {}, None)] * DOWN, FakeResp()))
        check("COS 一直回 503、ntfy 发到了：算送到了", mb.publish({"at": 1}), True)
        check("……COS 拒收改走信箱属于真实故障，直推群",
              warned_ok("状态没存上腾讯云，这一份改走手机信箱发到了"), (1, [], True, False))
        logs.clear()
        mb = mailbox(cos=COS)
        net = FakeNet(urllib.error.HTTPError("https://cos", 503, "busy", {}, None), FakeResp(), FakeResp())
        use(net)
        check("COS 回一次 503、再写一次存上了：算送到了", mb.publish({"at": 1}), True)
        check("……两次 PUT，存上了就只发一条 ntfy 通知", [m for _, m, _ in net.sent], ["PUT", "PUT", "POST"])
        check("……瞬态重试记 INFO，无 WARNING",
              (logs.warnings(), bool(logs.infos("第一次没成，第 2 次成了"))), ([], True))
        logs.clear()
        d = tmpdir()
        mb = mailbox(cos=COS, state_dir=d)
        mb.quota.mark_full("测试")
        logs.clear()
        net = FakeNet()
        use(net)
        check("额度已满时 COS 照存：算送到了（10-02 22:56 起这里被记成没上报）", mb.publish(BIG), True)
        check("……只有 COS 的 PUT，ntfy 一个请求都没有", [m for _, m, _ in net.sent], ["PUT"])
        check("……不记 WARNING (the quota's own WARNING is once a day)", logs.warnings(), [])

    def c_timeout_one_reason():
        logs.clear()
        mb = mailbox()
        net = FakeNet(TimeoutError("The read operation timed out"), TimeoutError("The read operation timed out"))
        use(net)
        check("没配 COS、ntfy 连超时两次：没送到", mb.publish({"at": 1}), False)
        check("……phone 自己不记 WARNING（调用方记那一条）", logs.warnings(), [])
        why = getattr(mb, "last_error", "")
        check("……原因写进 last_error：超时、试了 2 次",
              ("timed out" in why, "试了 2 次" in why), (True, True))
        check("……两次之间停了一下", mb.slept, [1])
        logs.clear()
        mb = mailbox(cos=COS)
        use(FakeNet(*[urllib.error.URLError("timed out")] * DOWN, TimeoutError("t1"), TimeoutError("t2")))
        check("COS 和 ntfy 都不通：没送到", mb.publish({"at": 1}), False)
        check("……原因两边都说", ("腾讯云 COS" in mb.last_error, "ntfy" in mb.last_error), (True, True))

    def d_retry_rules():
        mb = mailbox()
        net = FakeNet(ntfy_error(429, 42901, "limit reached: too many requests", {"Retry-After": "7"}), FakeResp())
        use(net)
        logs.clear()
        check("42901（请求太密）：等一会儿再试一次就送到", mb.publish({"at": 1}), True)
        check("……一共两次请求", len(net.sent), 2)
        check("……按 Retry-After 等了 7 秒", mb.slept, [7])
        check("……瞬态重试记 INFO，无 WARNING",
              (logs.warnings(), bool(logs.infos("发到手机信箱第一次没成"))), ([], True))
        mb = mailbox()
        net = FakeNet(ntfy_error(502), FakeResp())
        use(net)
        check("502（ntfy 前面的网关，09-23 / 10-05 见过）：再试一次", (mb.publish({"at": 1}), len(net.sent)), (True, 2))
        check("……先停 RETRY_AFTER 秒", mb.slept, [1])
        mb = mailbox()
        net = FakeNet(ntfy_error(400, 40001, "bad"))
        use(net)
        check("400：同样的内容再发也是 400，不重试", (mb.publish({"at": 1}), len(net.sent)), (False, 1))
        mb = mailbox()
        net = FakeNet(quota_full())
        use(net)
        check("42908：不重试", (mb.publish({"at": 1}), len(net.sent)), (False, 1))

    def e_pieces():
        logs.clear()
        mb = mailbox()
        net = FakeNet(FakeResp(), ntfy_error(502), FakeResp(), FakeResp(), FakeResp())
        use(net)
        check("第 2 片碰上一次 502：这一片重试，整份送到", mb.publish(BIG), True)
        check("……切片瞬态重试记 INFO，无 WARNING",
              (logs.warnings(), bool(logs.infos("发到手机信箱第一次没成"))), ([], True))
        pieces = [json.loads(b) for _, b in net.posts()]
        check("……四片都到了 ntfy（同一个 sid，序号 0-3 各一次）",
              (len({p["sid"] for p in pieces}), sorted({p["i"] for p in pieces})), (1, [0, 1, 2, 3]))
        logs.clear()
        mb = mailbox()
        net = FakeNet(FakeResp(), TimeoutError("t1"), TimeoutError("t2"))
        use(net)
        check("第 2 片两次都超时：这份没送到", mb.publish(BIG), False)
        check("……剩下的片不发（拼不起来）", len(net.sent), 3)
        check("……不记 WARNING（调用方记那一条）", logs.warnings(), [])
        check("……last_error 说是第 2 片", "第 2 片" in getattr(mb, "last_error", ""), True)

    def ntfy_lines(*events):
        return ("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n").encode("utf-8")

    def f_backlog_read_again():
        logs.clear()
        mb = mailbox()
        use(FakeNet(TimeoutError("The read operation timed out")))
        check("开机读信箱超时：先给空的", mb.fetch(), [])
        check("……不记 WARNING（#41，08-31 到 10-02 共 11 次）", logs.warnings(), [])
        check("……记下要补读", getattr(mb, "backlog_missed", False), True)
        now = int(time.time())
        skip = phone.pack(PIN, {"action": "skip_today", "queue": "早班"})
        later = phone.pack(PIN, {"action": "debug_mode", "days": 1})
        net = FakeNet(FakeResp(ntfy_lines({"id": "b1", "time": now - 3600, "event": "message", "message": skip})),
                      FakeResp(ntfy_lines({"id": "o", "time": now, "event": "open"},
                                          {"id": "s1", "time": now, "event": "message", "message": later})))
        use(net)
        backlog, live = [], []
        mb.listen(live.append, lambda: not net.queue and len(live) >= 1, on_backlog=backlog.extend)
        check("手机通道连上后补读到关机期间按的那条",
              [(b.get("action"), b["_meta"]["via"]) for b in backlog], [("skip_today", "backlog")])
        check("……补读的那条走开机积压那条路（on_backlog），不当成在线按的", [b.get("action") for b in live], ["debug_mode"])
        check("……先补读、再订阅", ("poll=1" in net.sent[0][0], "poll=1" in net.sent[1][0]), (True, False))
        check("……补读完就不再补", mb.backlog_missed, False)
        check("……开机读信箱超时补读：真实异常直推群（绝不压进日报）",
              warned_ok("开机时没读到手机信箱"), (1, [], True, False))
        check("……that line carries why the boot read failed",
              any("timed out" in m for m in logs.warnings() if "开机时没读到" in m), True)

    class Idle(FakeResp):
        """An open stream that times out reading after its lines (ntfy sent nothing more)."""

        def __iter__(self):
            yield from io.BytesIO(self._body)
            raise TimeoutError("The read operation timed out")

    def g_stream_drops():
        logs.clear()
        mb = mailbox()
        t = int(time.time()) - 100
        net = FakeNet(FakeResp(ntfy_lines({"id": "o", "time": t, "event": "open"},
                                          {"id": "k", "time": t + 45, "event": "keepalive"})),
                      TimeoutError("The read operation timed out"),
                      ntfy_error(502),
                      urllib.error.URLError(ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。")),
                      FakeResp(ntfy_lines({"id": "o2", "time": t + 90, "event": "open"})),
                      TimeoutError("again"))
        use(net)
        mb.listen(lambda b: None, lambda: len(net.sent) >= 6)
        check("……每次断开记一行 INFO", len(logs.infos("手机通道断了")), 3)
        check("……重连从读到的最后一行接着要（不是固定的 10 分钟）",
              [u.split("since=")[1] for u, _, _ in net.sent[1:4]], [str(t + 45 - 30)] * 3)
        check("……真实断线重连后记一条 WARNING 直推群",
              warned_ok("手机通道断过"), (1, [], True, False))
        logs.clear()
        mb = mailbox()
        net = FakeNet(Idle(ntfy_lines({"id": "o", "time": t, "event": "open"})),
                      FakeResp(ntfy_lines({"id": "o2", "time": t + 90, "event": "open"})), TimeoutError("again"))
        use(net)
        mb.listen(lambda b: None, lambda: len(net.sent) >= 3)
        check("an open stream that only timed out reading (idle) and came back: no WARNING at all",
              logs.warnings(), [])
        check("……INFO for the drop and the reconnect",
              (len(logs.infos("手机通道断了")), bool(logs.infos("又连上了"))), (1, True))
        logs.clear()
        mb = mailbox()
        mb.OUTAGE_SEC = 0                  # "ten minutes" without waiting ten minutes
        net = FakeNet(TimeoutError("t1"), ntfy_error(502), TimeoutError("t3"), FakeResp(b""), TimeoutError("t5"))
        use(net)
        before = settled()
        mb.listen(lambda b: None, lambda: len(net.sent) >= 4)
        check("一直连不上到时限：一次断线只记一条 WARNING for the group", len(logs.warnings()), 1)
        check("……说清连不上多久、手机发的指令到不了", "手机通道连不上 ntfy" in (logs.warnings() or [""])[0], True)
        check("……it reached the group", len(pushed(before + 1)) - before, 1)
        check("……期间已报过群，恢复行改记 INFO 闭环（不重复刷群、不进日报）",
              bool(logs.infos("期间报过群")), True)

    def h_cos_beat_info():
        logs.clear()
        net = FakeNet(urllib.error.URLError("timed out"))
        use(net)
        hb = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None, cos=COS)
        check("COS 心跳超时一次、ntfy 心跳照发", hb.beat(), True)
        # Between beats a COS heartbeat is one try: the next beat is the retry (dispatch
        # relay-opt-round3b-1108), so a flaky link writes no red item per beat.
        check("……这一跳只写了一次（不在这一跳里重试）", sum(1 for _, m, _ in net.sent if m == "PUT"), 1)
        check("……不记 WARNING（10-03 00:16:44 那条）", logs.warnings(), [])
        check("……记一行 INFO", bool(logs.infos("腾讯云 COS")), True)
        use(FakeNet())
        check("the next COS beat works", hb.cos_beat(), True)
        check("……瞬态心跳重试恢复记 INFO，无 WARNING",
              (logs.warnings(), bool(logs.infos("心跳又写得进腾讯云了"))), ([], True))
        logs.clear()
        hb2 = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None, cos=COS)
        use(FakeNet(*[urllib.error.URLError("timed out")] * 3))
        hb2.cos_beat()
        hb2._cos_down -= hb2.COS_OUTAGE_SEC          # "ten minutes ago" without waiting
        before = settled()
        hb2.cos_beat()
        hb2.cos_beat()
        check("still failing 10 minutes on: one WARNING for the group", len(logs.warnings()), 1)
        check("……it says since when and that the App reads an old beat",
              "一直写不进腾讯云" in (logs.warnings() or [""])[0], True)
        check("……it reached the group", len(pushed(before + 1)) - before, 1)
        use(FakeNet())
        hb2.cos_beat()
        check("……期间已报过群，恢复记 INFO 闭环（不重复刷群、不进日报）",
              (len(logs.warnings()), bool(logs.infos("期间报过群"))), (1, True))

    def i_ntfy_count():
        logs.clear()
        q = phone.Quota(tmpdir())
        q.add("hb", 5)
        check("ntfy 自己的计数读进来", q.sync({"stats": {"messages": 240, "messages_remaining": 10}}), 240)
        check("……今天用了多少按 ntfy 的算（不是本机账本的 5）", q.total(), 240)
        q.add("state")
        check("……之后中继再发的照加", (q.total(), q.own()), (241, 6))
        check("……过了停跳线，心跳只走 COS", q.stops_beats(), True)
        check("没有 stats 的回答不算数，账本照旧", phone.Quota(tmpdir()).sync({"error": "x"}), None)
        q2 = phone.Quota(tmpdir())
        q2.sync({"stats": {"messages": 250, "messages_remaining": 0}})
        check("ntfy 说剩 0 条：记成今天满了，一条 WARNING", (q2.full(), len(logs.warnings())), (True, 1))
        hb = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None,
                             account=lambda: {"stats": {"messages": 150, "messages_remaining": 100}})
        hb.sync_quota()
        check("心跳的节奏跟着 ntfy 的计数走（150 条 → 5 分钟一跳）", hb.interval(), phone.HB_SLOW_SEC)
        net = FakeNet(FakeResp(json.dumps({"limits": {"messages": 250},
                                           "stats": {"messages": 12, "messages_remaining": 238}}).encode()))
        use(net)
        check("ntfy_account：GET /v1/account，解出 stats", phone.ntfy_account()["stats"]["messages"], 12)
        check("……问的是 ntfy.sh/v1/account", net.sent[0][:2], ("https://ntfy.sh/v1/account", "GET"))
        plain = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None)
        check("测试里给了假心跳就不去问 ntfy 的计数", plain._account, None)
        check("线上（不给 post）才问", phone.Heartbeat(TOPIC, tmpdir())._account, phone.ntfy_account)

    def j_budget():
        d = tmpdir()
        mb = mailbox(cos=COS, state_dir=d)
        mb.quota.add("hb", phone.NOTICE_STOP_AT)
        net = FakeNet()
        use(net)
        check("今天已用到 230：状态照存 COS、算送到", mb.publish(BIG), True)
        check("……ntfy 的通知不发了（留给 bye 和手机的指令）", [m for _, m, _ in net.sent], ["PUT"])
        beats = []
        hb = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: beats.append(t), cos=COS)
        hb.quota.add("state", phone.HB_STOP_AT)
        net = FakeNet()
        use(net)
        check("今天已用到 200：ntfy 不再跳", (hb.beat(), beats), (False, []))
        check("……COS 心跳照写，App 照样看得到开机", [m for _, m, _ in net.sent], ["PUT"])
        check("……COS 上告诉 App 节奏放宽了", json.loads(net.sent[0][2])["every"] >= phone.HB_SLOW_SEC, True)

    for title, fn in (("#40 #52 #54：额度用完一天只说一次，之后不再去撞", a_quota_once),
                      ("#42 #47 #48：存进 COS 就算送到", b_cos_is_delivered),
                      ("#44：超时只给一个原因，不在每次尝试时报", c_timeout_one_reason),
                      ("#39 #49：429/5xx 停一下再试，42908 和其他 4xx 不试", d_retry_rules),
                      ("#51：切片先重试那一片，断了也只由调用方报一次", e_pieces),
                      ("#41：开机读信箱超时，等通道连上补读", f_backlog_read_again),
                      ("#45 #49 #57：断线重连是 INFO，连不上十分钟才 WARNING", g_stream_drops),
                      ("#56：COS 心跳一次超时是 INFO", h_cos_beat_info),
                      ("「今天 ntfy 已发 0 条」：用 ntfy 自己的计数", i_ntfy_count),
                      ("中继自己停在 250 之前", j_budget)):
        section(title, fn)

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_phone_receipts():
    """Phone-order receipts: the relay's answer to each order shows on the phone page."""

    from ark_relay.features import modes

    print("[回执：记下来、最新在后、只留最近几条]")
    d = tmpdir()
    check("一开始是空的", modes.receipts(d), [])
    modes.add_receipt(d, "skip_shutdown", True, "已撤回还没用上的「下次跑完不关机」：下一趟早班/晚班跑完照常关机")
    modes.add_receipt(d, "set_stage", False, "没有这个字段")
    r = modes.receipts(d)
    check("两条", [(x["action"], x["ok"]) for x in r], [("skip_shutdown", True), ("set_stage", False)])
    check("带时间", all(len(x["at"]) == 11 for x in r), True)
    for i in range(20):
        modes.add_receipt(d, "x", True, str(i))
    check(f"最多 {modes.RECEIPTS_KEEP} 条", len(modes.receipts(d)), modes.RECEIPTS_KEEP)
    check("留的是最新的", modes.receipts(d)[-1]["text"], "19")


def _part_phone_sent():
    """A phone order keeps the time it was sent: in relay.log and on its receipt."""
    import json
    import logging
    from datetime import datetime

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                 "win32con", "win32file", "servicemanager", "win32process",
                 "win32security", "win32ts", "win32profile", "wmi", "pythoncom")

    import ark_relay.features.commands as C
    from ark_relay.features import phone as phone_channel
    from ark_relay.features import modes
    from ark_relay.features import phone
    from ark_relay.core.config import SERVER_TZ

    class Grab(logging.Handler):
        def __init__(self):
            super().__init__()
            self.lines = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    grab = Grab()
    phone.log.addHandler(grab)
    phone.log.setLevel(logging.INFO)

    T = int(datetime(2026, 9, 30, 8, 46, 23, tzinfo=SERVER_TZ).timestamp())
    ENV = {"id": "rkCjnh9nJkyU", "time": T + 2, "event": "message"}

    print("[收到指令：relay.log 记发出时刻、ntfy 收到时刻和 id]")
    body = phone.stamp({"ts": T, "body": {"action": "skip_today", "queue": "晚班"}}, ENV, "live")
    line = grab.lines[-1] if grab.lines else ""
    check("记了一行", line.startswith("📱 收到手机指令 skip_today："), True)
    check("行里有信封 ts 的北京时刻", "09-30 08:46:23 发出" in line, True)
    check("行里有 ntfy 收到时刻", "ntfy 09-30 08:46:25 收到" in line, True)
    check("行里有 ntfy id", "rkCjnh9nJkyU" in line, True)
    check("说明是在线收到", line.endswith("在线收到"), True)
    check("_meta 带上 sent / id / via", (body["_meta"]["sent"], body["_meta"]["ntfy_id"], body["_meta"]["via"]),
          (T, "rkCjnh9nJkyU", "live"))
    check("原指令键不动", {k: v for k, v in body.items() if k != "_meta"}, {"action": "skip_today", "queue": "晚班"})

    print("\n[页面自己的刷新 / 看着 不记行（每次开页面都发，会淹掉指令）]")
    n = len(grab.lines)
    phone.stamp({"ts": T, "body": {"action": "refresh"}}, ENV, "live")
    phone.stamp({"ts": T, "body": {"action": "watch"}}, ENV, "live")
    check("没多出行", len(grab.lines), n)

    class Eng:
        def scripts_running(self):
            return False

    class Notes:
        def send(self, *a, **k):
            return False

    class Log:
        def info(self, *a, **k): pass
        def warning(self, *a, **k): pass
        def exception(self, *a, **k): pass

    class HB:
        def watch(self): pass

    def run(stamped):
        d = tmpdir()
        got = []
        real = C.apply_command
        C.apply_command = lambda b: (got.append(dict(b)), (True, "今天（2026-09-30）将跳过队列「晚班」"))[1]
        try:
            phone_channel._make_phone_cmd(Eng(), Notes(), Log(), HB(), lambda *_: None, d)(stamped)
        finally:
            C.apply_command = real
        return got, modes.receipts(d)

    print("\n[在线指令：回执多存 sent，文字不变，指令体里没有 _meta]")
    got, rec = run(phone.stamp({"ts": T, "body": {"action": "skip_today", "queue": "晚班"}}, ENV, "live"))
    check("apply_command 收到的就是原指令", got, [{"action": "skip_today", "queue": "晚班"}])
    check("回执 sent = 发出的 月-日 时:分", rec[-1].get("sent"), "09-30 08:46")
    check("回执文字照原样", rec[-1]["text"], "今天（2026-09-30）将跳过队列「晚班」")

    print("\n[开机读积压：回执存 sent，文字不加前缀（页面按 sent / at 自己显示两个时刻）]")
    got, rec = run(phone.stamp({"ts": T, "body": {"action": "skip_today", "queue": "晚班"}}, ENV, "backlog"))
    check("apply_command 收到的就是原指令", got, [{"action": "skip_today", "queue": "晚班"}])
    check("回执文字照原样，不加「发出 / 执行」前缀", rec[-1]["text"], "今天（2026-09-30）将跳过队列「晚班」")
    check("sent 照样存", rec[-1].get("sent"), "09-30 08:46")
    check("积压那一行说是开机读的", grab.lines[-1].endswith("开机读信箱积压"), True)

    print("\n[没有 _meta 的老调用：照旧，不带 sent]")
    got, rec = run({"action": "skip_today", "queue": "晚班"})
    check("照旧执行", got, [{"action": "skip_today", "queue": "晚班"}])
    check("没有 sent 键", "sent" in rec[-1], False)

    print("\n[add_receipt 直接调用：sent 可选]")
    d = tmpdir()
    modes.add_receipt(d, "debug_mode", True, "开了", sent=T)
    modes.add_receipt(d, "debug_mode", True, "开了")
    r = modes.receipts(d)
    check("给了就存", r[0].get("sent"), "09-30 08:46")
    check("没给就没有", "sent" in r[1], False)

    print("\n[太老丢弃时也记发出时刻]")
    old = json.dumps({"v": 1, "kind": "cmd", "pin": "p", "ts": T, "body": {"action": "x"}})
    check("丢掉", phone.unpack("p", old, now=T + 30 * 3600), None)
    check("那一行有发出时刻", "09-30 08:46:23 发出" in grab.lines[-1], True)

    print("\n[月卡没带 at：按发出时刻记，不按机器收到的时刻（11-08 [D-07]）]")
    _b = {"action": "monthcard"}
    phone_channel._monthcard_stamp_at(_b, None, {"ntfy_time": 1762560000})
    check("用 ntfy 的发出时刻", _b.get("at"), "2025-11-08T00:00:00+00:00")
    _b = {"action": "monthcard"}
    phone_channel._monthcard_stamp_at(_b, None, None)
    check("什么时刻都没有：不编一个", "at" in _b, False)


def _part_phone_silent():
    """phone.state_payload says when the relay block or tomorrow's plan could not be
built (audit docs/SILENT-FAILURES-AUDIT.md, phone.py:1862 and :1884).
    """
    import logging
    import types
    from unittest import mock

    from ark_relay.features import modes
    from ark_relay.features import phone, snapshot
    from ark_relay.core import plan


    class Grab(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.records = []

        def emit(self, record):
            self.records.append(record)

        def said(self, words):
            out = [r for r in self.records if r.levelno >= logging.WARNING and words in r.getMessage()]
            self.records.clear()
            return len(out)


    grab = Grab()
    phone.log.addHandler(grab)
    cfg = types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()), okww_dir=str(tmpdir()))
    sd = tmpdir()


    def payload():
        with mock.patch.object(snapshot, "read_runtime", lambda: {}):
            return phone.state_payload(cfg, sd)


    print("[relay block raising]")
    getattr(phone, "_last_error", {}).clear()
    with mock.patch.object(modes, "debug_active", side_effect=RuntimeError("state broke")):
        st = payload()
        check("relay carries only _错误 (audit A3; was {})", st.get("relay"), {"_错误": "RuntimeError: state broke"})
        check("one WARNING", grab.said("中继那一段"), 1)
        payload()
        check("same condition again -> no second WARNING", grab.said("中继那一段"), 0)
    st = payload()
    check("works -> a dict with its keys", isinstance(st["relay"], dict) and "调试模式" in st["relay"], True)
    check("works -> no WARNING", grab.said("中继那一段"), 0)
    with mock.patch.object(modes, "debug_active", side_effect=RuntimeError("state broke")):
        payload()
        check("broken again after it worked -> WARNING again", grab.said("中继那一段"), 1)

    print("[plan.next_plan raising]")
    getattr(phone, "_last_error", {}).clear()
    with mock.patch.object(plan, "next_plan", side_effect=ValueError("bad queue")):
        st = payload()
        check("plan stays \"\" (type unchanged)", st.get("plan"), "")
        check("one WARNING", grab.said("明日安排"), 1)
        payload()
        check("same condition again -> no second WARNING", grab.said("明日安排"), 0)
    with mock.patch.object(plan, "next_plan", return_value="📅 明日安排"):
        check("works -> the plan text", payload().get("plan"), "📅 明日安排")
        check("works -> no WARNING", grab.said("明日安排"), 0)
    with mock.patch.object(plan, "next_plan", side_effect=ValueError("bad queue")):
        payload()
        check("broken again after it worked -> WARNING again", grab.said("明日安排"), 1)


def _part_phone_stale_cmd():
    """A phone command dropped as too old is marked handled (audit 9 A3, 2026-10-13)."""
    import io
    import json
    import logging
    import time
    import types
    import urllib.error
    import urllib.request

    from ark_relay.features import phone as phone_mailbox
    from ark_relay.features import phone

    PIN = "8964"
    TOPIC = "topic-abc"

    class FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(io.BytesIO(self._body))

        def read(self):
            return self._body

        def close(self):
            pass

    def ntfy_lines(*msgs):
        """ntfy's JSON stream: one `message` event per (id, raw message)."""
        now = int(time.time())
        return "\n".join(json.dumps({"id": mid, "time": now, "event": "message", "message": raw})
                         for mid, raw in msgs).encode() + b"\n"

    def cmd(body, ts):
        return json.dumps({"v": 1, "kind": "cmd", "pin": PIN, "ts": ts, "body": body})

    def use(body):
        fake = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request,
                                          urlopen=lambda req, timeout=None: FakeResp(body)),
            error=urllib.error)
        phone_mailbox.urllib = fake

    class Logs(logging.Handler):
        def __init__(self):
            super().__init__()
            self.lines: list[str] = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    logs = Logs()
    phone.log.addHandler(logs)
    phone.log.setLevel(logging.INFO)

    now = int(time.time())
    OLD = cmd({"action": "refresh"}, now - phone.MAX_AGE - 3600)
    NEW = cmd({"action": "refresh"}, now - 60)
    FOREIGN = json.dumps({"v": 1, "kind": "cmd", "pin": "0000", "ts": now - phone.MAX_AGE - 3600, "body": {}})
    STATE = json.dumps({"v": 1, "kind": "state", "pin": PIN, "ts": now - 60, "body": {}})
    BACKLOG = ntfy_lines(("m-old", OLD), ("m-new", NEW), ("m-foreign", FOREIGN), ("m-state", STATE))

    def too_old_lines():
        return sum("太老了" in line for line in logs.lines)

    print("[boot read: a too-old command is marked handled, and logged once]")
    state = tmpdir()
    use(BACKLOG)
    mb = phone.Mailbox(TOPIC, PIN, state)
    got = mb._read_backlog()
    check("only the fresh command runs", [c["_meta"]["ntfy_id"] for c in got], ["m-new"])
    check("the too-old command's id is marked handled (not a wrong PIN, not a state)",
          sorted(mb._seen), ["m-new", "m-old"])
    mb2 = phone.Mailbox(TOPIC, PIN, state)          # the next boot
    check("the mark survives a restart", "m-old" in mb2._seen, True)
    before = too_old_lines()
    check("the next boot does not run anything again", mb2._read_backlog(), [])
    check("and does not log the too-old command again", too_old_lines() - before, 0)

    print("\n[held stream: a too-old command is marked handled]")
    state = tmpdir()
    use(ntfy_lines(("s-old", OLD)))
    mb = phone.Mailbox(TOPIC, PIN, state)
    calls = []

    def stop():
        """False for the loop check and the one line; True once the stream ends."""
        calls.append(1)
        return len(calls) > 2

    mb.listen(lambda c: None, stop)
    check("the stream marks it handled", mb._seen, ["s-old"])
    check("on disk too", phone.Mailbox(TOPIC, PIN, state)._seen, ["s-old"])


def _part_phone_state():  # noqa: C901
    """手机页那一份状态包：形状、大小、去重、额度。全程注入假网络。"""
    import io
    import json
    import time
    import types
    import urllib.error

    from ark_relay.features import phone
    from ark_relay.features import phone as phone_cos_store, phone as phone_heartbeat, phone as phone_mailbox, phone as phone_quota

    PIN = "8964"

    def bare(bodies):
        """The command bodies without phone.stamp's "_meta" (when / how it arrived)."""
        return [{k: v for k, v in b.items() if k != "_meta"} for b in bodies]

    # ---------------------------------------------------------------- 假网络
    #
    # phone.py 里所有网络都走 `urllib.request.*`。整块换掉，测试进程绝不出网。

    class FakeResp:
        def __init__(self, body: bytes = b"", status: int = 200):
            self.status = status
            self._body = body
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(io.BytesIO(self._body))

        def read(self):
            return self._body

        def close(self):
            self.closed = True

    class FakeNet:
        """Records every request; hands back canned responses."""

        def __init__(self):
            self.sent: list[tuple[str, bytes, dict]] = []
            self.queue: list = []

        def urlopen(self, req, timeout=None):
            self.sent.append((req.full_url, req.data or b"", dict(req.headers)))
            if not self.queue:
                return FakeResp(b"")
            nxt = self.queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    # phone.py's network code lives in these sibling modules; each reads its own urllib.
    NET_MODULES = (phone_quota, phone_cos_store, phone_mailbox, phone_heartbeat)

    def with_net(net, fn):
        saved = [m.urllib for m in NET_MODULES]
        fake = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=saved[0].request.Request, urlopen=net.urlopen),
            error=urllib.error)
        for m in NET_MODULES:
            m.urllib = fake
        try:
            return fn()
        finally:
            for m, s in zip(NET_MODULES, saved, strict=True):
                m.urllib = s

    # ---------------------------------------------------------------- state_payload

    print("[state_payload 的形状：手机页靠这几个键渲染，少一个就是一块空白]")

    FULL = {
        "MAA": {"关卡": "1-7", "理智药": 9},
        "MaaEnd": {"Stage": "藏剑谷", "MedicineNumb": 2},
        "OK-WW": {"WhichToFarm": "残象聚落"},
        "ark-relay": "跑着",
        "程序": {"MAA.exe": True, "Endfield.exe": False, "MaaEnd.exe": True},
        "OK-WW配置": {"一大坨": "不该出现在手机包里"},
    }

    STATE = tmpdir()
    AUTOMAS = tmpdir()

    models = AUTOMAS / "app" / "models"
    models.mkdir(parents=True)
    (models / "user_config.py").write_text('''
class MaaUserConfig(ConfigBase):
    def __init__(self):
        ## 刷取关卡
        self.Stage = ConfigItem(
            "Info", "Stage", "AT-4"
        )
        ## 选关模式
        self.StageMode = ConfigItem(
            "Info", "StageMode", "Fixed", OptionsValidator(["Fixed", "Auto"])
        )
        ## 失败重试上限
        self.RunTimesLimit = ConfigItem(
            "Info", "RunTimesLimit", 3
        )


class OkwwUserConfig(ConfigBase):
    def __init__(self):
        ## 刷什么
        self.WhichToFarm = ConfigItem(
            "Task", "WhichToFarm", "", OptionsValidator(["残象聚落", "无音区"])
        )
''', encoding="utf-8")

    (AUTOMAS / "config").mkdir()
    SCRIPTS = {"s1": "MAA", "s2": "MaaEnd", "s3": "OK-WW"}
    (AUTOMAS / "config" / "ScriptConfig.json").write_text(json.dumps(
        {"instances": [{"uid": u} for u in SCRIPTS],
         **{u: {"Info": {"Name": n}} for u, n in SCRIPTS.items()},
         # The MAA user, Info / Task as AUTO-MAS saves them (snapshot._mas reads the
         # same two groups from the backend).
         "s1": {"Info": {"Name": "MAA"}, "SubConfigsInfo": {"UserData": {
             "instances": [{"uid": "u1"}],
             "u1": {"Info": {"Stage": "AT-4", "MedicineNumb": 0, "StageMode": "Fixed",
                             "SeriesNumb": "6", "Annihilation": "Close"},
                    "Task": {"IfFight": True, "IfActivityFirst": False,
                             "ActivityStageIndex": 2}}}}}}), encoding="utf-8")
    QUEUES = {"早班": ("09:00", ["s1", "s2", "s3"]), "晚班": ("21:30", ["s1"])}
    qdoc: dict = {"instances": []}
    for i, (name, (at, sids)) in enumerate(QUEUES.items()):
        qdoc["instances"].append({"uid": f"q{i}"})
        qdoc[f"q{i}"] = {"Info": {"Name": name, "TimeEnabled": True, "StartUpEnabled": False},
                         "SubConfigsInfo": {
                             "TimeSet": {"instances": [], "t0": {"Info": {"Enabled": True, "Time": at}}},
                             "QueueItem": {"instances": [], **{f"i{n}": {"Info": {"ScriptId": sid}}
                                                               for n, sid in enumerate(sids)}}}}
    (AUTOMAS / "config" / "QueueConfig.json").write_text(
        json.dumps(qdoc, ensure_ascii=False), encoding="utf-8")

    cfg = types.SimpleNamespace(automas_dir=str(AUTOMAS),
                                maaend_dir=str(tmpdir()),
                                okww_dir=str(tmpdir()))

    from ark_relay.core import plan
    from ark_relay.features import snapshot

    saved_read, saved_plan = snapshot.read_runtime, plan.next_plan
    snapshot.read_runtime = lambda: dict(FULL)
    plan.next_plan = lambda automas_dir: "明天：早班 MAA/MaaEnd/OK-WW"
    try:
        out = phone.state_payload(cfg, STATE)
    finally:
        snapshot.read_runtime, plan.next_plan = saved_read, saved_plan

    for key in ("at", "config", "run", "queues", "relay", "options", "master", "plan"):
        check(f"有 {key} 这个键", key in out, True)
    check("at 是秒级时间戳（页面靠它算「多久以前」和挑最新的一份）",
          isinstance(out["at"], int) and abs(out["at"] - time.time()) < 5, True)

    check("只发明日方舟那一段（另两个游戏走母本，发 MAS 的值会误导人）",
          sorted(out["config"]), ["MAA"])
    check("手机上要显示的字段留下（从 ScriptConfig.json 读，不用快照里的旧值）",
          out["config"]["MAA"],
          {"关卡": "AT-4", "理智药": 0, "剿灭": "Close", "作战开关": True,
           "活动关优先": False, "活动关序号": 2})
    check("手机上不显示的字段不发（整包塞不下）",
          [k for k in ("关卡链", "连战", "关卡模式") if k in out["config"]["MAA"]], [])
    check("快照里的大块头没混进来（OK-WW配置/进程原文）",
          [k for k in out if k in ("OK-WW配置", "程序")], [])

    check("run 里给出服务状态", out["run"]["服务"], "跑着")
    check("run 里只列真在跑的进程", sorted(out["run"]["在跑的"]), ["MAA.exe", "MaaEnd.exe"])

    check("queues 是列表，每项带「名」（页面用它做班次下拉）",
          [q["名"] for q in out["queues"]], ["早班", "晚班"])
    check("queues 每项保留原有字段", out["queues"][0]["脚本"],
          ["MAA", "MaaEnd", "OK-WW"])
    check("快照里没有队列那一段（关机前那一推）：名单照样从配置文件读出",
          [(q["名"], q["定时"], q["脚本"]) for q in out["queues"]],
          [("早班", True, ["MAA", "MaaEnd", "OK-WW"]), ("晚班", True, ["MAA"])])
    # The real plan text, minus the maintenance notices it fetches from the web.
    saved_maint = plan.maintenance_lines
    snapshot.read_runtime, plan.maintenance_lines = (lambda: {}), (lambda day: [])
    try:
        both = phone.state_payload(cfg, STATE)
    finally:
        snapshot.read_runtime, plan.maintenance_lines = saved_read, saved_maint
    check("名单和排班文字说的是同一组班次（10-07 10:55 名单空、文字两班）",
          ["09:00" in both["plan"], "21:30" in both["plan"], [q["名"] for q in both["queues"]]],
          [True, True, ["早班", "晚班"]])

    from ark_relay.features import modes as _modes
    _modes._store(STATE).set("modes", "debug_until", "2000-01-01 00:00")
    snapshot.read_runtime, plan.next_plan = (lambda: dict(FULL)), (lambda automas_dir: "")
    try:
        check("调试模式过了结束时间就发空串（手机上不再显示「开着」）",
              phone.state_payload(cfg, STATE)["relay"]["调试模式"], "")
        print("\n[relay 刷声骸: the old three for a farm by time, the target and its counts when farming by main stat]")
        from ark_relay.features import echofarm as _ef
        _ef._store(STATE).set("queues", "echo_farm", {"name": "千傀重楼", "until": "2026-11-20 08:15",
                                                        "started": "2026-11-20 03:30"})
        check("by time: exactly the old fields", phone.state_payload(cfg, STATE)["relay"]["刷声骸"],
              {"名字": "千傀重楼", "到": "2026-11-20 08:15", "从": "2026-11-20 03:30"})
        _ef._store(STATE).set("queues", "echo_farm", {"name": "千傀重楼", "until": "2026-11-20 08:15",
                                                        "started": "2026-11-20 03:30", "target_stat": "治疗效果加成",
                                                        "target_set": "茜染怀想之花", "target_count": 30,
                                                        "已出": 4, "总捡": 61, "未读出": 2, "参考剩余分钟": 412})
        check("by main stat: the target and its counts", phone.state_payload(cfg, STATE)["relay"]["刷声骸"],
              {"名字": "千傀重楼", "到": "2026-11-20 08:15", "从": "2026-11-20 03:30", "目标词条": "治疗效果加成",
               "目标套装": "茜染怀想之花", "目标数": 30, "已出": 4, "总捡": 61, "未读出": 2, "参考剩余分钟": 412})
        _ef._store(STATE).pop("queues", "echo_farm")
        _modes._store(STATE).set("modes", "debug_until", "2999-01-01 00:00")
        check("调试模式还在期内照发结束时间",
              phone.state_payload(cfg, STATE)["relay"]["调试模式"], "2999-01-01 00:00")
    finally:
        snapshot.read_runtime, plan.next_plan = saved_read, saved_plan
        _modes._store(STATE).pop("modes", "debug_until")

    for key in ("调试模式", "下次别关机", "周本", "周常"):
        check(f"relay 里有「{key}」", key in out["relay"], True)
    check("relay.周常 三件套齐全（页面读的是这三个）",
          sorted(out["relay"]["周常"]), sorted(["剿灭", "周常乐园", "周本"]))
    check("「下次别关机」是布尔，页面拿它决定按钮文案",
          isinstance(out["relay"]["下次别关机"], bool), True)

    check("中文标注按「脚本|路径」发过去，正是页面查表用的键",
          out["options"]["_labels"].get("MAA|Info.Stage"), "刷取关卡")
    check("另一个脚本的标注也读得到",
          out["options"]["_labels"].get("OK-WW|Task.WhichToFarm"), "刷什么")
    check("不在 SHOWN 里的标注不发（154 条全发会撑爆单条消息）",
          "MAA|Info.RunTimesLimit" in out["options"]["_labels"], False)

    check("plan 发出去了", out["plan"].startswith("明天："), True)
    for game in ("MAA", "MaaEnd", "OK-WW"):
        check(f"master 里有 {game} 这一段", game in out["master"], True)

    print("\n[快照读不到时：明说读不到，其余照发——页面才能标「这是上次的」]")
    snapshot.read_runtime = lambda: (_ for _ in ()).throw(ConnectionError("AUTO-MAS 没开"))
    plan.next_plan = lambda automas_dir: (_ for _ in ()).throw(OSError("读不了"))
    try:
        broken = phone.state_payload(cfg, STATE)
    finally:
        snapshot.read_runtime, plan.next_plan = saved_read, saved_plan

    check("AUTO-MAS 没开（关机那一推）：config 照样从配置文件读出",
          broken["config"]["MAA"]["关卡"], "AT-4")
    nofile = types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=cfg.maaend_dir,
                                   okww_dir=cfg.okww_dir)
    snapshot.read_runtime = lambda: {}
    try:
        blind = phone.state_payload(nofile, STATE)
    finally:
        snapshot.read_runtime = saved_read
    check("配置文件读不到：config 里留一条 _错误，页面据此弹警告",
          list(blind["config"]), ["_错误"])
    check("_错误 里带上异常类型，不是干巴巴一句「出错」",
          blind["config"]["_错误"].startswith("FileNotFoundError:"), True)
    check("配置文件读不到：班次名单是空列表，不是缺键", blind["queues"], [])
    check("plan 读不到时给空串，不是缺键", broken["plan"], "")

    print("\n[queues / relay that cannot be built carry `_错误`, not [] / {} (status-channel audit A3)]")
    # [] read on the App as "every game in the shift", {} as switches off, weekly not
    # done, no month cards - as if real.
    from ark_relay.features import weeklyboss
    saved_rows, saved_wb = plan.queue_rows, weeklyboss.WeeklyBossGate.settings
    plan.queue_rows = lambda automas_dir: (_ for _ in ()).throw(OSError("ScriptConfig 读不了"))
    weeklyboss.WeeklyBossGate.settings = lambda self: (_ for _ in ()).throw(ValueError("坏了"))
    # The real plan runs here too: keep its maintenance notices off the web, as above. Run
    # 38363145659 (Windows) sat in those official-site fetches until the 180 s limit.
    plan.maintenance_lines = lambda day: []
    phone._last_error.pop("relay", None)
    try:
        marked = phone.state_payload(cfg, STATE)
    finally:
        plan.queue_rows, weeklyboss.WeeklyBossGate.settings = saved_rows, saved_wb
        plan.maintenance_lines = saved_maint
    check("queues: one row holding only _错误",
          marked["queues"], [{"_错误": "OSError: ScriptConfig 读不了"}])
    check("relay: _错误 with the exception", marked["relay"], {"_错误": "ValueError: 坏了"})
    check("AUTO-MAS 没开：班次名单照样从配置文件读出",
          [q["名"] for q in broken["queues"]], ["早班", "晚班"])
    # 快照那一段全靠 AUTO-MAS，它没开着就什么都读不到；页面对 run/queues 缺失是
    # 容错的（`(snap && snap.queues) || []`），但下面这几个键页面直接取值，必须还在。
    for key in ("at", "config", "relay", "options", "master", "plan"):
        check(f"快照炸了，{key} 还在", key in broken, True)
    check("relay 那一段和快照无关，照样有内容",
          "下次别关机" in broken["relay"], True)

    # ---------------------------------------------------------------- publish

    print("\n[publish：什么都不砍。通道不是 4096，那只是「转成附件」的分界]")

    mb = phone.Mailbox("topic-abc", PIN, tmpdir())
    check("有 topic 有 pin 才算启用", mb.enabled, True)
    check("没配 topic 就是没启用", phone.Mailbox("", PIN, tmpdir()).enabled, False)
    check("没配 pin 就是没启用", phone.Mailbox("t", "", tmpdir()).enabled, False)

    net = FakeNet()
    off = phone.Mailbox("", "", tmpdir())
    check("没启用时 publish 直接返回 False", with_net(net, lambda: off.publish({"at": 1})), False)
    check("没启用时一个网络请求都没发", net.sent, [])

    net = FakeNet()
    net.queue.append(FakeResp(b"ok"))
    check("小状态包发得出去", with_net(net, lambda: mb.publish({"at": 1, "x": "y"})), True)
    url, body, headers = net.sent[0]
    check("发到自己的 topic", url, f"{phone.NTFY}/topic-abc")
    check("标题标明是 state（页面靠 kind 区分状态和指令）",
          headers.get("Title"), "state")
    check("小包保持明文", "body" in json.loads(body.decode()), True)
    check("收回来解得开且内容一致",
          phone.unpack(PIN, body.decode())["body"], {"at": 1, "x": "y"})

    big = {"at": 1,
           "options": {"_labels": {f"MAA|Info.键{i}": f"中文标注{i}" for i in range(150)}},
           "plan": "明天早班要跑的东西" * 40}
    check("这份状态明文确实超过内联分界",
          len(phone.pack(PIN, big, "state").encode()) > phone.Mailbox.INLINE_MAX, True)

    net = FakeNet()
    net.queue.append(FakeResp(b"ok"))
    check("超线的状态照样发得出去", with_net(net, lambda: mb.publish(big)), True)
    wire = net.sent[0][1]
    check("能压进内联就压，省手机一次取附件", "gz" in json.loads(wire.decode()), True)
    check("压缩没丢东西：options 和 plan 都还在",
          phone.unpack(PIN, wire.decode())["body"], big)

    # Random text does not compress. This used to be the path where fields got dropped;
    # now it simply goes out whole and ntfy turns it into an attachment.
    import random

    random.seed(826)
    noise = "".join(random.choice("0123456789abcdef") for _ in range(20000))


    payload = {"at": 1, "plan": noise[:5000], "options": {"x": noise[5000:15000]},
               "config": {"MAA": {"关卡": "AT-4"}}}
    net = FakeNet()
    for _ in range(10):
        net.queue.append(FakeResp(b"ok"))
    with_net(net, lambda: mb.publish(payload))
    wires = [s[1] for s in net.sent]
    check("压不下去就切成多条，而不是走附件", len(wires) > 1, True)
    # Attachments expire after three hours; the state pushed before the machine shuts
    # down at night is exactly the one read the next morning. Ordinary messages last
    # twelve hours, so oversized states are split into those.
    check("每一条都在内联分界之内（不会被转成附件）",
          max(len(w) for w in wires) <= phone.Mailbox.INLINE_MAX, True)
    parts = [json.loads(w.decode()) for w in wires]
    check("每条都带同一个 sid", len({p["sid"] for p in parts}), 1)
    check("序号从 0 连到 n-1", [p["i"] for p in parts], list(range(len(parts))))
    check("每条都写明总共几条", {p["n"] for p in parts}, {len(parts)})
    check("每条的 pin 都在（半路截获也认不出内容）", {p["pin"] for p in parts}, {PIN})

    import base64 as _b64, gzip as _gz

    blob = "".join(p["gzp"] for p in sorted(parts, key=lambda x: x["i"]))
    back = json.loads(_gz.decompress(_b64.b64decode(blob)).decode("utf-8"))
    check("拼起来一个字段都不少", back, payload)
    check("明日安排还在", "plan" in back, True)
    check("选项表还在", "options" in back, True)

    print("\n[少一片就当没有：绝不把半份状态当完整的显示]")
    short = parts[:-1]
    blob2 = "".join(p["gzp"] for p in sorted(short, key=lambda x: x["i"]))
    broke = False
    try:
        _gz.decompress(_b64.b64decode(blob2 + "=" * (-len(blob2) % 4)))
    except Exception:  # noqa: BLE001
        broke = True
    check("缺一片就解不开，不会解出半份", broke, True)
    check("总数写在每一片上，凑没凑齐一看便知", short[0]["n"] > len(short), True)

    mb.RETRY_AFTER = 0
    net = FakeNet()
    net.queue.append(urllib.error.URLError("网断了"))
    check("断一次、第二次通了：算发出去了",
          with_net(net, lambda: mb.publish({"at": 1})), True)
    check("确实发了两次", len(net.sent), 2)
    net = FakeNet()
    net.queue += [TimeoutError("读超时"), urllib.error.URLError("网断了")]
    check("连断两次返回 False，不抛（调用方才能去别的渠道)",
          with_net(net, lambda: mb.publish({"at": 1})), False)
    check("只试两次，不无限重试", len(net.sent), 2)
    net = FakeNet()
    net.queue.append(FakeResp(b"", status=500))
    check("服务器 500 也算没发出去",
          with_net(net, lambda: mb.publish({"at": 1})), False)
    check("服务器答了话就不重复发", len(net.sent), 1)

    # ---------------------------------------------------------------- fetch

    print("\n[fetch：PIN 不对的不执行、状态回音不当指令、执行过的不再执行一遍]")


    def ntfy_lines(*items) -> bytes:
        out = []
        for mid, msg in items:
            out.append(json.dumps({"id": mid, "event": "message", "message": msg},
                                  ensure_ascii=False))
        return ("\n".join(out) + "\n").encode()


    MB_STATE = tmpdir()
    mb2 = phone.Mailbox("topic-abc", PIN, MB_STATE)
    lines = ntfy_lines(
        ("m1", phone.pack(PIN, {"action": "run_now", "queue": "早班"})),
        ("m2", phone.pack("0000", {"action": "run_now", "queue": "晚班"})),
        ("m3", phone.pack(PIN, {"at": 1}, "state")),
        ("m4", "这不是 JSON"),
        ("m5", phone.pack(PIN, {"action": "skip_shutdown"})),
    )
    lines += json.dumps({"event": "keepalive"}).encode() + b"\n"
    net = FakeNet()
    net.queue.append(FakeResp(lines))
    got = with_net(net, lambda: mb2.fetch())
    check("只把 PIN 对的、kind=cmd 的当指令",
          bare(got), [{"action": "run_now", "queue": "早班"}, {"action": "skip_shutdown"}])
    check("每条带上从哪来（_meta：信封 ts、ntfy id、开机积压）",
          [(b["_meta"]["ntfy_id"], b["_meta"]["via"], isinstance(b["_meta"]["sent"], int)) for b in got],
          [("m1", "backlog", True), ("m5", "backlog", True)])
    check("请求里带上 poll=1（一次取完，不是轮询）",
          "poll=1" in net.sent[0][0], True)

    net = FakeNet()
    net.queue.append(FakeResp(lines))
    check("同一批消息第二次取：一条都不再执行（否则同一条指令跑两趟）",
          with_net(net, lambda: mb2.fetch()), [])
    check("记住的只有指令的 id，状态和坏消息不占名额（2026-09-15 名额被 watch 和状态挤满，旧指令重放）",
          sorted(mb2._seen), ["m1", "m5"])
    check("名额够一个早上的 watch 续租（8 分钟一条）用两周", phone.SEEN_KEEP >= 2000, True)

    net = FakeNet()
    net.queue.append(FakeResp(lines))
    check("换个新实例（下次开机）照样记得已经执行过",
          with_net(net, lambda: phone.Mailbox("topic-abc", PIN, MB_STATE).fetch()), [])

    net = FakeNet()
    net.queue.append(FakeResp(lines + ntfy_lines(
        ("m9", phone.pack(PIN, {"action": "debug_mode"})))))
    check("同一批里新来的那条要执行",
          bare(with_net(net, lambda: mb2.fetch())), [{"action": "debug_mode"}])

    net = FakeNet()
    net.queue.append(urllib.error.URLError("取不到"))
    check("取不到就返回空表，不抛", with_net(net, lambda: mb2.fetch()), [])

    net = FakeNet()
    check("没启用的信箱不取也不联网",
          (with_net(net, lambda: off.fetch()), net.sent), ([], []))

    # ---------------------------------------------------------------- listen

    print("\n[listen：长连接上收到的指令，同样要过 PIN 和去重]")

    got: list[dict] = []
    mb3 = phone.Mailbox("topic-abc", PIN, tmpdir())
    stream = ntfy_lines(
        ("s1", phone.pack("9999", {"action": "run_now"})),
        ("s2", phone.pack(PIN, {"at": 1}, "state")),
        ("s3", phone.pack(PIN, {"action": "run_now", "queue": "早班"})),
        ("s3", phone.pack(PIN, {"action": "run_now", "queue": "早班"})),
    )
    net = FakeNet()
    net.queue.append(FakeResp(stream))
    rounds = {"n": 0}


    def stop_after_first():
        # False while the stream is being consumed, True once it is exhausted.
        return rounds["n"] > 0 and not net.queue


    def on_cmd(body):
        got.append(body)
        rounds["n"] += 1


    with_net(net, lambda: mb3.listen(on_cmd, stop_after_first))
    check("PIN 不对的没被执行，状态回音没被执行，重复 id 只执行一次",
          bare(got), [{"action": "run_now", "queue": "早班"}])
    check("长连接收到的标 live", [b["_meta"]["via"] for b in got], ["live"])
    check("订阅带 since，重连时补得回漏掉的（不带就永远丢）",
          "since=" in net.sent[0][0], True)

    print("\n[close：停服务时要能立刻掐断连接，不然 STOP_PENDING 卡满 30 秒]")
    r = FakeResp(b"")
    mb3._resp = r
    mb3.close()
    check("连接被关掉", r.closed, True)
    check("关完把引用清掉", mb3._resp, None)
    mb3.close()
    check("重复关不抛", True, True)

    # ---------------------------------------------------------------- 心跳额度

    print("\n[心跳额度：ntfy 每 IP 每天 250 条，超了要放慢而不是继续闷头跳]")

    HB_STATE = tmpdir()
    posts: list[bytes] = []
    hb = phone.Heartbeat("topic-abc", HB_STATE, post=lambda p, t: posts.append(p))

    check("没人看的时候不算在线（租约没开）", hb.watched(), False)
    hb.watch()
    check("说了「我在看」就在租约内", hb.watched(), True)
    hb._lease = time.time() - 1
    check("租约过期就不再跳（没人看时一条都不发）", hb.watched(), False)

    check("没跳过时今天是 0", hb.sent_today(), 0)
    for _ in range(3):
        hb.beat()
    check("跳一次记一次", hb.sent_today(), 3)
    check("没到快档线用 30 秒间隔", hb.interval(), phone.HEARTBEAT_SEC)

    hb.quota.add("state", phone.HB_FAST_UNTIL - 3 - 1)
    check("差一条到快档线，还是快的", hb.interval(), phone.HEARTBEAT_SEC)
    hb.quota.add("state")
    check("状态片也算进去：到快档线就放慢到 5 分钟", hb.interval(), phone.HB_SLOW_SEC)
    hb.quota.add("state", phone.HB_SLOW_UNTIL - phone.HB_FAST_UNTIL)
    check("到慢档线再放慢到 30 分钟", hb.interval(), phone.HB_CRAWL_SEC)
    check("三档线都在 250 之内、从快到慢", 0 < phone.HB_FAST_UNTIL < phone.HB_SLOW_UNTIL < phone.NTFY_DAILY_LIMIT, True)
    check("慢档之后至少给状态留 60 条（15 份 4 片的状态）",
          phone.NTFY_DAILY_LIMIT - phone.HB_SLOW_UNTIL >= 60, True)
    check("放慢档确实慢一个量级",
          phone.HB_SLOW_SEC >= 10 * phone.HEARTBEAT_SEC, True)

    qf = hb.quota._file()
    qf.write_text("这不是 JSON", encoding="utf-8")
    check("账本坏了当 0，不抛（抛了整个心跳线程就死了）", (hb.sent_today(), hb.quota.total()), (0, 0))
    qf.unlink()
    check("账本没了当 0", hb.quota.total(), 0)
    # ntfy's day resets at midnight UTC (docs.ntfy.sh/config,
    # visitor-message-daily-limit) = 08:00 Beijing; keyed by the local date, 00-08
    # would land on the wrong day.
    from datetime import datetime as _dt, timezone as _tz
    _bj8 = _dt(2026, 10, 2, tzinfo=_tz.utc).timestamp()   # 2026-10-02 08:00 Beijing = 00:00 UTC
    check("北京 07:59 还算前一个 ntfy 日", phone.Quota.day(_bj8 - 60), "2026-10-01")
    check("北京 08:00 起算新的一天", phone.Quota.day(_bj8), "2026-10-02")
    check("账本按 UTC 日期分文件", phone.Quota.day() in qf.name, True)
    hb.quota.add("hb", 2)
    hb.quota.mark_full()
    check("full 标记不算进条数", hb.quota.total(), 2)

    dead = phone.Heartbeat("topic-abc", tmpdir(),
                           post=lambda *_: (_ for _ in ()).throw(OSError("网断了")))
    check("发失败返回 False", dead.beat(), False)
    check("发失败不许记数（否则网一断就自己把额度耗光）", dead.sent_today(), 0)

    full_posts = []
    fullhb = phone.Heartbeat("t", tmpdir(), post=lambda p, t: full_posts.append(p))
    fullhb.quota.mark_full()
    check("ntfy 说过今天额度用完（42908）：心跳不再去撞", (fullhb.beat(), full_posts), (False, []))

    # ---- The beat has to carry the cadence it is beating at ----
    # The page decides "no heartbeat for a while = powered off" from a fixed window.
    # Once the relay drops to one beat every 5 minutes, that verdict is wrong for
    # three and a half minutes out of every five - a red 「关机中」 while the queue
    # is running. The page cannot guess the cadence; this message is the only
    # place it can learn it.
    _sent = []
    _hb = phone.Heartbeat("t", tmpdir(), post=lambda payload, title: _sent.append(payload))
    check("正常节奏报 30", (_hb.beat(), _sent[-1]), (True, b"hb 30"))
    _hb.quota.add("state", phone.HB_FAST_UNTIL)
    check("过了快档线报 300", (_hb.beat(), _sent[-1]), (True, b"hb 300"))
    _hb.quota.add("state", phone.HB_SLOW_UNTIL - _hb.quota.total())
    check("过了慢档线报 1800", (_hb.beat(), _sent[-1]), (True, b"hb 1800"))
    check("报的就是 interval() 说的那个",
          _sent[-1].decode(), f"hb {_hb.interval()}")
    _hb.quota.add("state", phone.HB_STOP_AT - _hb.quota.total())
    _n = len(_sent)
    check("到停跳线（200）：ntfy 一跳都不发了", (_hb.beat(), len(_sent)), (False, _n))
    check("停跳线在慢档线之后、250 之前，给状态和手机留着",
          phone.HB_SLOW_UNTIL < phone.HB_STOP_AT < phone.NOTICE_STOP_AT < phone.NTFY_DAILY_LIMIT, True)

    # ---------------------------------------------------------------- state pieces in the ledger, no retry on 429

    print("\n[状态每一片都记进今天的账；429 不重试，一片失败剩下的不发]")


    def http_error(code: int, ntfy_code: int, text: str):
        body = json.dumps({"code": ntfy_code, "http": code, "error": text}).encode()
        return urllib.error.HTTPError("https://ntfy.sh/x", code, "Too Many Requests", {}, io.BytesIO(body))


    QSTATE = tmpdir()
    qmb = phone.Mailbox("topic-abc", PIN, QSTATE)
    qmb.RETRY_AFTER = 0
    net = FakeNet()
    with_net(net, lambda: qmb.publish(payload))      # the incompressible multi-piece state from above
    n_pieces = len(net.sent)
    check("每一片都记进今天的账", qmb.quota.count("state"), n_pieces)
    check("心跳和状态共用一本账（同一个 state 目录）",
          phone.Heartbeat("topic-abc", QSTATE).quota.total(), n_pieces)

    net = FakeNet()
    net.queue.append(http_error(429, 42908, "limit reached: daily message quota reached"))
    check("今天额度满：这份状态算没发出去", with_net(net, lambda: qmb.publish(payload)), False)
    check("第一片被拒，剩下的片不再发（缺一片手机也拼不起来）", len(net.sent), 1)
    check("429 不重试（10-02 晚上 52 片每片都白试了两次）", len(net.sent), 1)
    check("42908 记成「今天满了」，心跳就不去撞", qmb.quota.full(), True)
    check("被拒的不记账", qmb.quota.count("state"), n_pieces)

    RSTATE = tmpdir()
    rmb = phone.Mailbox("topic-abc", PIN, RSTATE)
    rmb.RETRY_AFTER = 0          # 42901 is retried after a pause now; no real wait in tests
    net = FakeNet()
    net.queue.append(http_error(429, 42901, "limit reached: too many requests"))
    with_net(net, lambda: rmb.publish({"at": 1}))
    check("请求太密（42901，几秒就回来）不当成今天满了", rmb.quota.full(), False)

    # ---------------------------------------------------------------- refreshes already answered

    print("\n[刷新：已经有一份状态答过它，就不再发一份（一份 4 条）]")

    pushed: list[str] = []
    pusher = phone.StatePusher(lambda why: pushed.append(why) or True)
    check("还没发过状态：刷新照常答", pusher.answered(time.time()), False)
    pusher("开机")
    t_done = pusher._done
    check("开机那份发出去了", pushed, ["开机"])
    check("关机期间按的刷新（开机读积压时才到）：开机那份已经答了",
          pusher.answered(t_done - 3 * 3600), True)
    check("App 4 秒后补的那次刷新：刚发完的那份答了",
          pusher.answered(t_done + 4), True)
    check("窗口之内不重发", pusher.answered(t_done + phone.REFRESH_ANSWERED_SEC), True)
    check("窗口之外照常答", pusher.answered(t_done + phone.REFRESH_ANSWERED_SEC + 1), False)
    check("不知道什么时候问的：按现在算", pusher.answered(None), True)
    check("窗口比页面和 App 订阅时回看的 30 秒短（since=30s），发过的那份一定回放得到",
          phone.REFRESH_ANSWERED_SEC < 30, True)
    pusher("改完配置")
    check("改完配置从不省：它带着页面要看的改动", pushed, ["开机", "改完配置"])

    failed = phone.StatePusher(lambda why: False)
    failed("开机")
    check("没发出去的那份不算答过", failed.answered(time.time()), False)

    print("\n[开机读积压：每条指令不再各发一份状态，读完合成一份]")
    pushed.clear()
    with pusher.held():
        pusher("改完配置")
        pusher("改完配置")
        pusher("红按钮")
        check("积压读着的时候一份都不发", pushed, [])
    check("读完合成一份", len(pushed), 1)
    check("合成的那份写清是哪几种、几次", pushed[0], "改完配置、红按钮（3 次合成一次）")
    pushed.clear()
    with pusher.held():
        pass
    check("积压里没有要发的：一份都不多发", pushed, [])

    print("\n[停止前 / 关机前 never wait inside a held batch (status-channel audit A1)]")
    # SvcStop runs on its own thread while the engine's drain or the late backlog holds;
    # folded in, the stop push lost its exact label and went out after the kill timer.
    import threading
    pushed.clear()
    inside, release = threading.Event(), threading.Event()


    def _holder():
        with pusher.held():
            pusher("改完配置")
            inside.set()
            release.wait(5)


    th = threading.Thread(target=_holder)
    th.start()
    inside.wait(5)
    check("停止前 sent at once while another thread holds", pusher(phone.STOP_WHY), True)
    check("关机前 sent at once while another thread holds", pusher("关机前"), True)
    check("both went out under their own label", pushed, [phone.STOP_WHY, "关机前"])
    release.set()
    th.join(5)
    check("the held batch keeps only its own push", pushed, [phone.STOP_WHY, "关机前", "改完配置"])

    # ---------------------------------------------------------------- what the mailbox could not read

    print("\n[关机超过 ntfy 的 12 小时：读不到的那一段要记下来、带进状态，不能悄悄丢]")
    from ark_relay.core.statestore import StateStore


    def mark_on_disk(d):
        return StateStore(Path(d)).get("queues", "phone_mark")


    check("ntfy 只留 12 小时（https://docs.ntfy.sh/config/ cache-duration 默认 12h）",
          phone.NTFY_CACHE_SEC, 12 * 3600)

    B0 = tmpdir()
    fresh = phone.Mailbox("topic-abc", PIN, B0)
    check("头一次开机（盘上没记过读到哪儿）：不报空窗", fresh.blind, None)
    check("没有空窗时状态里是空表", phone.mailbox_status(B0), [])

    B1 = tmpdir()
    now = int(time.time())
    StateStore(B1).set("queues", "phone_mark", now - 13 * 3600)
    mb_gap = phone.Mailbox("topic-abc", PIN, B1)
    check("上次读到 13 小时前：记下一段读不到的",
          bool(mb_gap.blind) and mb_gap.blind["from"] == now - 13 * 3600, True)
    check("空窗止于开机读的时刻往前 12 小时",
          bool(mb_gap.blind) and abs(mb_gap.blind["to"] - (now - 12 * 3600)) <= 5, True)
    st = phone.mailbox_status(B1)
    check("状态里带着这一段（从 / 到 / 开机，unix 秒）",
          [(g["从"], abs(g["到"] - (now - 12 * 3600)) <= 5, abs(g["开机"] - now) <= 5) for g in st],
          [(now - 13 * 3600, True, True)])
    check("机器核对也看得到（report 带 blind）", mb_gap.report()["blind"], mb_gap.blind)
    snapshot.read_runtime, plan.next_plan = (lambda: dict(FULL)), (lambda automas_dir: "")
    try:
        check("state_payload 的 relay 里有「信箱空窗」",
              phone.state_payload(cfg, B1)["relay"].get("信箱空窗"), st)
    finally:
        snapshot.read_runtime, plan.next_plan = saved_read, saved_plan

    mb_gap._note_blind(now + 3600)
    kept = StateStore(B1).get("queues", "phone_blind")
    check("开机读没成、补读时更晚：同一次开机的空窗变长，只留一段",
          [(g["from"], abs(g["to"] - (now - 11 * 3600)) <= 5) for g in kept], [(now - 13 * 3600, True)])

    B2 = tmpdir()
    StateStore(B2).set("queues", "phone_mark", now - 11 * 3600)
    check("上次读到 11 小时前：ntfy 还留着，不报空窗", phone.Mailbox("topic-abc", PIN, B2).blind, None)

    check("没启用的信箱不判断空窗",
          phone.Mailbox("", "", B1).blind, None)

    B3 = tmpdir()
    StateStore(B3).set("queues", "phone_blind",
                       [{"from": i, "to": i + 1, "boot": i + 2} for i in range(phone.BLIND_KEEP)])
    StateStore(B3).set("queues", "phone_mark", now - 20 * 3600)
    phone.Mailbox("topic-abc", PIN, B3)
    kept = StateStore(B3).get("queues", "phone_blind")
    check(f"最多留 {phone.BLIND_KEEP} 段，新的那段在最后",
          (len(kept), kept[-1]["from"]), (phone.BLIND_KEEP, now - 20 * 3600))

    print("\n[读到哪儿要落盘：开机读完、长连接每 10 分钟、关通道时]")
    B4 = tmpdir()
    mb_mark = phone.Mailbox("topic-abc", PIN, B4)
    net = FakeNet()
    net.queue.append(FakeResp(json.dumps({"event": "message", "id": "x1", "time": now - 3 * 3600,
                                          "message": phone.pack(PIN, {"at": 1}, "state")}).encode() + b"\n"))
    with_net(net, lambda: mb_mark.fetch())
    check("开机读完：落盘的是问的那一刻（最新一条更早也一样）",
          abs((mark_on_disk(B4) or 0) - (now - 300)) <= 5, True)
    saved = mark_on_disk(B4)
    mb_mark._mark = saved + 60
    mb_mark._save_mark()
    check("长连接上 10 分钟内的 keepalive 不写盘", mark_on_disk(B4), saved)
    mb_mark._mark = saved + phone.MARK_SAVE_SEC
    mb_mark._save_mark()
    check("满 10 分钟写一次", mark_on_disk(B4), saved + phone.MARK_SAVE_SEC)
    mb_mark._mark = saved + phone.MARK_SAVE_SEC + 30
    mb_mark.close()
    check("关通道（停服务）时把最新读到的写下", mark_on_disk(B4), saved + phone.MARK_SAVE_SEC + 30)
    check("下次开机读到的是上次写下的",
          phone.Mailbox("topic-abc", PIN, B4)._prev_mark, saved + phone.MARK_SAVE_SEC + 30)

    net = FakeNet()
    net.queue.append(urllib.error.URLError("取不到"))
    B5 = tmpdir()
    with_net(net, lambda: phone.Mailbox("topic-abc", PIN, B5).fetch())
    check("开机读没成：不写读到哪儿（不然下次会把没读的当读过）", mark_on_disk(B5), None)

    # ---------------------------------------------------------------- a whole day's count

    print("\n[一天的账：照 10-02 那样开着 App 测一晚上，也落在 250 以内]")
    import os as _os
    _big = {"at": 1, "options": {"x": _b64.b64encode(_os.urandom(9600)).decode()}}   # incompressible; ~13 KB as gzip+base64
    _net = FakeNet()
    with_net(_net, lambda: phone.Mailbox("t", PIN, tmpdir()).publish(_big))
    PIECES = len(_net.sent)
    check("一份 13 KB 的状态是 4 片（和线上一样）", PIECES, 4)

    day = phone.Heartbeat("t", tmpdir(), post=lambda p, t: None)
    states = [0]


    def push_state_sim():
        states[0] += 1
        day.quota.add("state", PIECES)


    for _ in range(3):
        push_state_sim()
    OPEN_S = 4 * 3600
    refresh_at = {int(i * OPEN_S / 21) for i in range(21)}
    config_at = {int((i + 0.5) * OPEN_S / 5) for i in range(5)}
    last_beat = -10 ** 9
    for t in range(OPEN_S):
        if t in refresh_at or t in config_at:
            push_state_sim()
        if t - last_beat >= day.interval():
            day.quota.add("hb")
            last_beat = t
    push_state_sim()          # before shutdown
    total = day.quota.total()
    print(f"    （模拟：{states[0]} 份状态 × {PIECES} 片 + {day.quota.count('hb')} 跳 = {total} 条）")
    check("整天落在 250 以内，还留着至少 20 条余量", total <= phone.NTFY_DAILY_LIMIT - 20, True)

    print("\n[state folder not writable: the quota WARNING still goes once (status-channel audit A4)]")
    # _write swallows OSError, so the day's `full` flag never reached the disk and every
    # later 42908 sent another group WARNING.
    import logging
    _warns: list = []


    class _Count(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                _warns.append(record.getMessage())


    _qlog = phone.log
    _qh = _Count()
    _qlog.addHandler(_qh)
    try:
        nowrite = tmpdir() / "file-not-folder"
        nowrite.write_text("x", encoding="utf-8")       # mkdir under a file fails
        qa, qb = phone.Quota(nowrite / "state"), phone.Quota(nowrite / "state")
        first, second, other = qa.mark_full("a"), qa.mark_full("b"), qb.mark_full("c")
    finally:
        _qlog.removeHandler(_qh)
    check("the first call notes it", first, True)
    check("a second call does not", second, False)
    check("nor the other Quota on the same folder (mailbox / heartbeat)", other, False)
    check("one WARNING", sum("额度用完" in m for m in _warns), 1)
    check("full() holds for the day", (qa.full(), qb.full(), qa.stops_beats()), (True, True, True))

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_phone_state_cos():
    """The whole state on Tencent COS, one notice on ntfy (the user, 2026-10-02 22:22)."""
    import hashlib
    import io
    import json
    import time
    import types
    import urllib.error

    from ark_relay.features import phone
    from ark_relay.features import phone as phone_cos_store, phone as phone_heartbeat, phone as phone_mailbox, phone as phone_quota
    from ark_relay.features.evidence import Cos

    PIN = "8964"
    TOPIC = "topic-abc"

    class FakeResp:
        def __init__(self, body: bytes = b"", status: int = 200):
            self.status = status
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._body

    class FakeNet:
        """Records every request (url, method, body, headers); canned answers in order."""

        def __init__(self, *answers):
            self.sent: list[tuple[str, str, bytes, dict]] = []
            self.queue = list(answers)

        def urlopen(self, req, timeout=None):
            self.sent.append((req.full_url, req.get_method(), req.data or b"",
                              {k.lower(): v for k, v in req.header_items()}))
            if not self.queue:
                return FakeResp()
            nxt = self.queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    # phone.py's network code lives in these sibling modules; each reads its own urllib.
    NET_MODULES = (phone_quota, phone_cos_store, phone_mailbox, phone_heartbeat)

    def with_net(net, fn):
        saved = [m.urllib for m in NET_MODULES]
        fake = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=saved[0].request.Request, urlopen=net.urlopen),
            error=urllib.error)
        for m in NET_MODULES:
            m.urllib = fake
        try:
            return fn()
        finally:
            for m, s in zip(NET_MODULES, saved, strict=True):
                m.urllib = s

    COS = Cos("AKIDtest", "secret", "ark-evidence-1", "ap-shanghai")
    import random

    random.seed(7)
    BIG = {"at": 1790000000, "options": {f"k{i}": "".join(random.choice("abcdefghijk甲乙丙丁")
                                                          for _ in range(40)) for i in range(400)}}

    print("[对象名：由 topic 推出，App 算的是同一个]")
    key = phone.state_key(TOPIC)
    check("state/ 下、sha256(topic) 前 32 位、.json",
          key, "state/" + hashlib.sha256(TOPIC.encode()).hexdigest()[:32] + ".json")
    check("大小写、首尾空格不影响（App 存 topic 时转小写、去空格）",
          phone.state_key("  TOPIC-ABC \n"), key)
    check("名字里看不出 topic", TOPIC in key, False)

    print("\n[state_cos：机器没配 COS 就是老路子]")
    cfg_none = types.SimpleNamespace(cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="")
    check("缺 COS_* 时返回 None", phone.state_cos(cfg_none), None)
    cfg_all = types.SimpleNamespace(cos_secret_id="a", cos_secret_key="b",
                                    cos_bucket="ark-evidence-1", cos_region="ap-shanghai")
    c = phone.state_cos(cfg_all)
    check("配齐了给出这个桶的客户端", (c.host, c.prefix), ("ark-evidence-1.cos.ap-shanghai.myqcloud.com", ""))

    print("\n[大状态：整份进 COS，ntfy 只发一条通知]")
    mb = phone.Mailbox(TOPIC, PIN, tmpdir(), cos=COS)
    net = FakeNet()
    t0 = int(time.time())
    check("发出去了", with_net(net, lambda: mb.publish(BIG)), True)
    check("一共两次请求：一次 PUT 到 COS，一次 POST 到 ntfy",
          [(m, u.split("/")[2]) for u, m, _, _ in net.sent],
          [("PUT", COS.host), ("POST", "ntfy.sh")])
    url, _, put_body, put_h = net.sent[0]
    check("PUT 到 state_key", url, f"https://{COS.host}/{key}")
    check("对象公开读（App 没有 COS 密钥）", put_h.get("x-cos-acl"), "public-read")
    check("不许缓存（不然 App 读到旧状态）", put_h.get("cache-control"), "no-store")
    check("带签名", put_h.get("authorization", "").startswith("q-sign-algorithm=sha1&q-ak=AKIDtest"), True)
    back = phone.unpack(PIN, put_body.decode("utf-8"))
    check("存上去的就是 ntfy 那份信封：PIN 对得上、kind=state、解出来一字不差",
          (back or {}).get("kind"), "state")
    check("……body 原样", (back or {}).get("body"), BIG)
    def no_ts(raw):
        d = json.loads(raw)
        d.pop("ts", None)
        return d

    check("……就是 pack(gz=True) 那一份（除了时间戳，一字节不差）",
          no_ts(put_body), no_ts(phone.pack(PIN, BIG, "state", gz=True)))
    check("确实压了（gz 字段）", "gz" in json.loads(put_body), True)
    _, _, note, note_h = net.sent[1]
    parts = note.decode("ascii").split(" ")
    check("通知格式 `state <ts> <字节数>`", (parts[0], len(parts)), ("state", 3))
    check("通知里的时间是这次发的", abs(int(parts[1]) - t0) <= 2, True)
    check("通知里的字节数就是对象的大小", int(parts[2]), len(put_body))
    check("通知很短（远在 4096 之内）", len(note) < 64, True)
    check("通知的 Title 还是 state", note_h.get("title"), "state")
    check("通知不是 JSON：老页面、老中继 unpack 都当没看见", phone.unpack(PIN, note.decode()), None)
    check("ntfy 额度只记了一条", mb.quota.count("state"), 1)

    print("\n[小状态：也存 COS（开 App 时读得到最新的），ntfy 照旧发整条，老 App 不受影响]")
    mb_s = phone.Mailbox(TOPIC, PIN, tmpdir(), cos=COS)
    net = FakeNet()
    check("发出去了", with_net(net, lambda: mb_s.publish({"at": 1})), True)
    check("PUT 一次 + 整条状态一次", [m for _, m, _, _ in net.sent], ["PUT", "POST"])
    check("ntfy 上那条就是对象本身", net.sent[1][2], net.sent[0][2])

    print("\n[COS 存不上：照旧切片发，什么都不丢]")
    # A connection that is down is tried again inside the 8 s (netretry, dispatch
    # relay-opt-round3-1108 O-03); COS's own answers (403, 302) are not.
    from ark_relay.core import notify as netretry
    netretry._sleep = lambda s: None
    for label, errs, puts in (("COS 拒绝（403）", [urllib.error.HTTPError(
            f"https://{COS.host}/{key}", 403, "Forbidden", {}, io.BytesIO(b""))], 1),
            ("连不上 COS", [urllib.error.URLError("网断了")] * netretry.ATTEMPTS, netretry.ATTEMPTS),
            ("COS 回的不是 2xx（302）", [FakeResp(status=302)], 1)):
        mb_f = phone.Mailbox(TOPIC, PIN, tmpdir(), cos=COS)
        net = FakeNet(*errs)
        ok = with_net(net, lambda: mb_f.publish(BIG))
        posts = [b for u, m, b, _ in net.sent if m == "POST"]
        check(f"{label}：还是发出去了", ok, True)
        check(f"{label}：PUT 试了 {puts} 次", sum(1 for _, m, _, _ in net.sent if m == "PUT"), puts)
        check(f"{label}：退回切片（多条，每条带 gzp）",
              len(posts) > 1 and all("gzp" in json.loads(p) for p in posts), True)

    print("\n[没配 COS 的机器：完全是老路子，不碰 COS]")
    mb_n = phone.Mailbox(TOPIC, PIN, tmpdir())
    net = FakeNet()
    with_net(net, lambda: mb_n.publish(BIG))
    check("一次 PUT 都没有", [m for _, m, _, _ in net.sent if m == "PUT"], [])
    check("照旧切片", len(net.sent) > 1, True)

    print("\n[只有状态进 COS：指令、bye 之类不碰]")
    net = FakeNet()
    with_net(net, lambda: mb.publish({"action": "x"}, kind="cmd"))
    check("kind=cmd 不 PUT", [m for _, m, _, _ in net.sent], ["POST"])

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_receipt_target():
    """A receipt says when its order was sent to the second and which setting or queue it was about
(audit 11-08 D-07, relay side; dispatch relay-opt-round6-1108 R6-04; modes.add_receipt,
phone_channel.receipt_target).
    """
    import json
    import logging
    import types

    # phone_channel imports win32event at module level (Windows only); nothing here calls it.
    sys.modules.setdefault("win32event", types.ModuleType("win32event"))

    from ark_relay.features import modes
    from ark_relay.features import phone as phone_channel


    T = 1762570800     # 2026-11-08 11:00:00 Beijing

    print("[一次保存两项：同一分钟、同一个动作，靠 ts 和 target 分得开]")
    sd = tmpdir()
    modes.add_receipt(sd, "set_master", True, "刷取关卡：TO-5", sent=T, target="终末地:AutoEssence/AutoEssenceMenu")
    modes.add_receipt(sd, "set_master", True, "领取方式：单倍领取", sent=T + 1, target="终末地:AutoEssence/AutoEssenceObtainMode")
    got = json.loads((sd / modes._RECEIPTS).read_text(encoding="utf-8"))
    check("同一分钟", [r["sent"] for r in got], [got[0]["sent"]] * 2)
    check("秒戳分得开", [r["ts"] for r in got], [T, T + 1])
    check("目标分得开", [r["target"] for r in got], ["终末地:AutoEssence/AutoEssenceMenu",
                                                   "终末地:AutoEssence/AutoEssenceObtainMode"])
    check("原来的键都还在（并增量附带 at_iso / sent_iso）", sorted(got[0]),
          sorted(["at", "at_iso", "action", "ok", "text", "sent", "sent_iso", "ts", "target"]))

    print("\n[没有发送时间、没有目标：不写这两项（形状和以前一样）]")
    sd = tmpdir()
    modes.add_receipt(sd, "refresh", True, "已刷新")
    check("只有原来的键（外加 at_iso，不含 sent/sent_iso/ts/target）",
          sorted(json.loads((sd / modes._RECEIPTS).read_text(encoding="utf-8"))[0]),
          sorted(["at", "at_iso", "action", "ok", "text"]))

    print("\n[哪种指令的目标是什么]")
    rt = phone_channel.receipt_target
    check("set_master", rt({"action": "set_master", "game": "终末地", "path": "AutoEssence/AutoEssenceMenu"}),
          "终末地:AutoEssence/AutoEssenceMenu")
    check("set_config", rt({"action": "set_config", "script": "MaaEnd", "path": "Task.IfSanity"}), "MaaEnd:Task.IfSanity")
    check("skip_today", rt({"action": "skip_today", "queue": "晚班"}), "晚班")
    check("unskip_today", rt({"action": "unskip_today", "queue": "早班"}), "早班")
    check("别的指令：没有", rt({"action": "run_now", "queue": "早班"}), "")

    print("\n[_phone_execute 把它跑的那条指令的目标交给回执]")
    seen = []
    phone_channel._phone_execute(lambda body: (True, "改好了"), type("N", (), {"send": lambda *a, **k: []})(),
                                 logging.getLogger("ark.test_phone"), lambda *a, **k: None,
                                 lambda a, s, ok, msg, **k: seen.append((a, s, k.get("target"))),
                                 {"action": "set_config", "script": "MAA", "path": "Stage.Stage", "value": "1-7"},
                                 "set_config", T, True)
    check("回执带上了目标", seen, [("set_config", T, "MAA:Stage.Stage")])


def _part_channel_down():
    """A channel that refuses a send is announced every time it refuses one."""
    import json, os

    TMP = tmpdir()
    os.environ.update(ARK_STATE_DIR=str(TMP), ARK_HISTORY_DIR=str(TMP),
                      SERVERCHAN_KEY="", WECOM_CORPID="", ARK_LLM_KEY="")
    from ark_relay.core.config import Config
    from ark_relay.core.notify import Notifier

    ERR1 = ("企业微信发送失败: 60020 not allow to access from your ip, "
            "hint: [1787373915609110759172198], from ip: 112.43.40.209")
    ERR2 = ("企业微信发送失败: 60020 not allow to access from your ip, "
            "hint: [9999999999999999999999999], from ip: 112.43.40.77")

    cfg = Config()

    import logging
    from ark_relay.features import errwatch
    from ark_relay.core import notify as _notify_mod

    lines = []
    class _Lines(logging.Handler):
        def emit(self, record):
            lines.append((record.getMessage(), getattr(record, errwatch.PUSHED, False)))
    _notify_mod.log.addHandler(_Lines())

    print("[every refused send is announced - the same fault again included]")
    sent = []
    class Cap(Notifier):
        # Keyword names must match the real signature, or a routing change goes astray here silently.
        def _fan_out(self, title, body, *, order=None, stop_on_first=False):
            sent.append(title)
            return list(self.took), {}

    n = Cap(cfg)
    n.took = ["Server酱"]
    n._announce_outage({"企业微信": ERR1}, ["Server酱"])
    check("first refusal announced", len(sent), 1)
    n._announce_outage({"企业微信": ERR2}, ["Server酱"])
    check("the same fault again: announced again", len(sent), 2)
    n2 = Cap(cfg)
    n2.took = ["Server酱"]
    n2._announce_outage({"企业微信": ERR1}, ["Server酱"])
    check("after a restart too", len(sent), 3)
    check("nothing kept on disk to stay quiet with",
          "channels_down" in json.loads((TMP / "state.json").read_text(encoding="utf-8")).get("queues", {})
          if (TMP / "state.json").exists() else False, False)
    check("the title names the channel", sent[-1], "🔌 推送通道故障：企业微信")

    print("\n[the log line for each refusal]")
    lines.clear()
    n._announce_outage({"企业微信机器人": "boom"}, ["Server酱"])
    check("one line per refusal", [m for m, _ in lines], ["企业微信机器人推送失败: boom"])
    check("the notice went by Server酱 only: errwatch still pushes the line", lines[0][1], False)
    lines.clear()
    n.took = ["企业微信机器人"]
    n._announce_outage({"Server酱": "boom"}, ["企业微信机器人"])
    check("the group robot took the notice: the line is marked as already in the group", lines[0][1], True)


def _part_cli_commands():
    """The two new CLI commands exist, parse, and hand off to the right code."""

    from ark_relay import __main__ as cli
    from ark_relay.features import collect_retry
    import argparse

    print("[evidence 命令：没配置的脚本什么也传不了，退出码 1，但不炸]")
    class Cfg:
        state_dir = tmpdir() / "state"; maaend_dir = None; maa_dir = None; okww_dir = None; history_dir = None
    Cfg.state_dir.mkdir(parents=True)
    rc = cli.cmd_evidence(Cfg, "MaaEnd", "", hours=2)     # a window is mandatory: the last two hours
    check("没东西可传就是 1", rc, 1)
    try:
        cli.cmd_evidence(Cfg, "MaaEnd", "2026-09-11/endfield/MaaEnd-06-17-17"); no_run = "accepted"
    except SystemExit as exc:
        no_run = str(exc)
    check("账本里没有那趟就拒绝，不悄悄全量", "--hours" in no_run)
    check("索引仍然写了一行", (Cfg.state_dir / "evidence" / "index.jsonl").exists())

    print("\n[collect-retry 命令：走的是 maybe_run，没有失败路线就说没有]")
    calls = []
    class FakeEng:
        pass
    cli._build_local_engine = lambda cfg: FakeEng()
    orig = collect_retry.maybe_run
    collect_retry.maybe_run = lambda eng, day=None: calls.append((eng, day)) or False
    try:
        rc = cli.cmd_collect_retry(Cfg, "2026-09-11")
    finally:
        collect_retry.maybe_run = orig
    check("调用了一次 maybe_run，带指定的日期", calls and calls[0][1] == "2026-09-11" and len(calls) == 1)
    check("退出码 0", rc, 0)

    print("\n[banners 命令：打印那一段、来源和核对，扣下的行让退出码变 1]")
    from ark_relay.features import banners as _bn
    from datetime import datetime, timedelta
    import io, contextlib
    def fake_collect(now, *, skland_token="", failed=None, notes=None, trace=None, **_):
        b = _bn.Banner("鸣潮", "身赴三途", ("景燃",), datetime(2026, 9, 10, 10, 0),
                       datetime.now().replace(microsecond=0) + timedelta(days=10))
        trace.ends |= _bn._stamps(b.end)
        trace.src("鸣潮", "当期", "库街区", "身赴三途 景燃")
        trace.checks.append("鸣潮：库街区=游戏公告 ✓")
        trace.problems.append("鸣潮｜版本资讯｜B 站｜BiliFeedProblem: page 1 listed nothing")
        notes["明日方舟"] = "09-18 03:59 之后开（还有 5 天）　下一池官方还没公告"
        return [b], {}
    orig_collect = _bn.collect
    _bn.collect = fake_collect
    Cfg.skland_token = ""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = cli.cmd_banners(Cfg)
    finally:
        _bn.collect = orig_collect
    out = buf.getvalue()
    check("打印了当期行", "身赴三途 · 景燃" in out)
    check("打印了来源", "库街区｜身赴三途 景燃" in out)
    check("编出来的预告被扣下并列出", "扣下的行" in out and "09-18 03:59 之后开" in out)
    check("有扣下的行时退出码 1", rc, 1)
    check("来源问题单列出来", "--- source problems" in out and "BiliFeedProblem: page 1 listed nothing" in out)

    print("\n[参数表认得这几个命令]")
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["local", "check", "test", "report", "collect-retry", "evidence", "banners"])
    check("choices 里有", set(p._actions[1].choices) >= {"collect-retry", "evidence", "banners"})


def _part_cmd_test_channels():
    """`python -m ark_relay test` must try every channel and name only the ones that took it."""
    import contextlib
    import io
    import os

    os.environ.update(ARK_STATE_DIR=str(tmpdir()), ARK_HISTORY_DIR=str(tmpdir()))
    from ark_relay import __main__ as relay_main
    from ark_relay.core import notify
    from ark_relay.core.config import Config

    class Chan:
        def __init__(self, ok):
            self.enabled, self.ok, self.got = True, ok, []

        def send_text(self, *a):
            if not self.ok:
                raise RuntimeError("refused")
            self.got.append(a)

    bot, sc = Chan(True), Chan(False)
    copied: list = []
    real_init = notify.Notifier.__init__

    def fake_init(self, cfg):
        real_init(self, cfg)
        self.wecom_bot, self.serverchan = bot, sc
        self.wecom = Chan(True)
        self.wecom.enabled = False

    notify.Notifier.__init__ = fake_init
    notify.Notifier._copy_alarm = lambda self, t, b: copied.append(t)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = relay_main.cmd_test(Config())
    text = out.getvalue()
    print(text)

    print("[the robot takes it, Server酱 refuses]")
    check("Server酱 was tried too", (len(bot.got), "Server酱: refused" in text), (1, True))
    check("success names only the robot", "✅ 已通过 企业微信机器人 发出" in text, True)
    check("Server酱 is not named as delivered", "企业微信机器人、Server酱" in text, False)
    check("a refused channel fails the self-test", rc, 1)
    check("not filed as a group alarm", copied, [])


def _part_command_table():
    """relay/README.md 的命令表必须和代码里的白名单一一对上。"""
    import re

    ROOT = Path(__file__).resolve().parents[1]
    code = (ROOT / "ark_relay" / "features" / "commands.py").read_text(encoding="utf-8")
    doc = (ROOT / "README.md").read_text(encoding="utf-8")

    allowed = set()
    for m in re.finditer(r"^(REVERSIBLE|MUTATING) = \{([^}]*)\}", code, re.M | re.S):
        allowed |= {x.strip().strip('"') for x in m.group(2).split(",") if x.strip()}
    listed = set(re.findall(r"^\| `(\w+)` \|", doc, re.M))

    if not allowed:
        fails.append("没从 commands.py 里读出白名单——正则该跟着代码改")
    missing = sorted(allowed - listed)
    extra = sorted(listed - allowed)
    if missing:
        fails.append(f"命令表漏了：{missing}（代码认，文档没写）")
    if extra:
        fails.append(f"命令表多了：{extra}（文档写了，代码不认）")

    print(f"  代码白名单 {len(allowed)} 个，文档表 {len(listed)} 个")
    for f in fails:
        print(f"  ✗ {f}")
    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_commands_gates():  # noqa: C901
    """往生产配置里写东西的那条路——四道闸门一道都不许塌。"""
    import json
    import os
    import urllib.error

    STATE = tmpdir()
    AUTOMAS = tmpdir()
    os.environ["ARK_STATE_DIR"] = str(STATE)
    os.environ["ARK_AUTOMAS_DIR"] = str(AUTOMAS)

    from datetime import datetime
    from ark_relay.features import commands
    from ark_relay.features import modes
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.core import texts

    # The real config's shape, cut down to what these gates touch: one script uuid,
    # one user uuid, Info/* per user and Game/WaitTime per script (docs/CONFIG.md).
    SID = "59da8762-8fa7-4f2b-9c1e-000000000001"
    UID = "b0c1d2e3-0000-0000-0000-000000000002"

    def sample() -> dict:
        return {SID: {
            "Info": {"Name": "MAA"},
            "Game": {"WaitTime": 60},
            "SubConfigsInfo": {"UserData": {UID: {"Info": {
                "Stage": "AT-4", "StageMode": "Fixed", "MedicineNumb": 0,
                "Annihilation": "Close", "RunTimesLimit": 3}}}}}}

    CFG = AUTOMAS / "config" / "ScriptConfig.json"

    def reset_cfg(data: "dict | None" = None) -> str:
        CFG.parent.mkdir(parents=True, exist_ok=True)
        for old in CFG.parent.glob("ScriptConfig.json.bak-*"):
            old.unlink()
        raw = json.dumps(data if data is not None else sample(),
                         ensure_ascii=False, indent=2)
        CFG.write_text(raw, encoding="utf-8")
        return raw

    def cfg_raw() -> str:
        return CFG.read_text(encoding="utf-8")

    def backups() -> list[Path]:
        return sorted(CFG.parent.glob("ScriptConfig.json.bak-*"))

    # ---------------------------------------------------------------- 闸门 ①

    print("[闸门① 白名单：不在表里的动作一律拒绝]")
    for bad in ("format_disk", "poweroff_now", "", "SET_STAGE", "set stage",
                "run_now; rm -rf", "set_config2", None, 123):
        ok, msg = commands.apply_command({"action": bad, "confirmed": True})
        check(f"拒绝 {bad!r}", (ok, "不在允许的清单里" in msg), (False, True))
        check(f"拒绝 {bad!r} 的话里不带原样的输入", bool(bad) and isinstance(bad, str) and bad in msg, False)
    check("完全没有 action 字段也拒绝",
          commands.apply_command({"confirmed": True})[0], False)
    # Trimmed, not rejected: a name with stray whitespace is still that action.
    check("前后空格会被去掉，不当成陌生动作",
          "不在允许的清单里" in commands.apply_command({"action": " set_stage "})[1], False)

    check("ALLOWED 就是两张表的并集",
          commands.ALLOWED, commands.REVERSIBLE | commands.MUTATING)
    # An action in both tables would take the reversible path and skip gate ②.
    check("两张表不许有交集（同名会绕过人工确认）",
          commands.REVERSIBLE & commands.MUTATING, set())

    print("\n[白名单里有名字，apply_command 里就必须有分支]")
    # Otherwise the button exists on the phone, does nothing, and reports nothing.

    def offline_mas(path, body=None, timeout=20):
        # What urlopen raises when nothing listens: the one shape that means "AUTO-MAS
        # is down" (annihilation._backend_unreachable); any other error means it is up.
        raise __import__("urllib.error").error.URLError(ConnectionRefusedError(61, "Connection refused"))

    commands._mas = offline_mas
    minimal = {
        "set_stage": {"value": ""}, "set_medicine": {"value": None},
        "set_wait_time": {"value": None}, "toggle_task": {"name": "x"},
        "set_config": {}, "set_master": {}, "run_now": {},
        "skip_today": {}, "unskip_today": {}, "debug_mode": {"off": True}, "alarm_hold": {"off": True}, "weekly_boss": {},
        "echo_farm": {"boss": 1, "until": "08:30"}, "echo_farm_stop": {},
        "echo_farm_until": {"until": "21:00"},
        "skip_shutdown": {"off": True},
        "tacet_shots": {"on": False},
        "monthcard": {"game": "明日方舟", "left": 3},
    }
    check("每个白名单动作都准备了样例指令",
          sorted(minimal), sorted(commands.ALLOWED))
    for action in sorted(commands.ALLOWED):
        reset_cfg()
        _, msg = commands.apply_command({"action": action, "confirmed": True,
                                         **minimal[action]})
        check(f"{action} 有人接手（不是「未处理的动作」）",
              msg.startswith("未处理的动作"), False)
    # Left installed on purpose: set_stage / set_medicine / set_wait_time now ask the
    # backend first and edit the file only when it does not answer. The file-path
    # checks below must test that branch deliberately, not because nothing happens
    # to listen on 127.0.0.1:36163. Sections that want a backend use with_mas().

    # ---------------------------------------------------------------- 闸门 ②

    print("\n[闸门② 会写盘的动作，没有人工确认就不许动]")
    for action in sorted(commands.MUTATING):
        before = reset_cfg()
        ok, msg = commands.apply_command({"action": action, "value": "1-7",
                                          "queue": "早班", "script": "MAA",
                                          "path": "Info.Stage", "game": "MAA"})
        check(f"{action} 未确认被拒", (ok, "人工确认" in msg), (False, True))
        # alerts 20261010 04:16:13: 「📱 配置没改成」 reached the group as 「动作 set_master 需要人工确认…」.
        check(f"{action} 拒绝的话里不带动作原名", action in msg, False)
        check(f"{action} 未确认时配置文件一个字节没动", cfg_raw(), before)
        check(f"{action} 未确认时不留备份", backups(), [])

    reset_cfg()
    ok, msg = commands.apply_command({"action": "skip_shutdown"})
    check("可逆动作不需要确认，直接放行", ok, True)

    # ---------------------------------------------------------------- _STAGE_RE

    print("\n[关卡号形状：不认识就拒，绝不「猜一个」]")
    for good in ("TO-5", "CE-6", "1-7", "LS-6", "AT-4", "S4-1", "H8-4"):
        check(f"{good} 是合法形状", bool(commands._STAGE_RE.match(good)), True)
    for bad in ("", "TO5", "TO-", "-5", "1-7-3", "TO-5 ", " TO-5",
                "ANNIHILATION-1", "1-7; rm -rf /", "剿灭-1", "TOOOO-5",
                'AT-4","MedicineNumb":99'):
        check(f"{bad!r} 不是合法形状", bool(commands._STAGE_RE.match(bad)), False)

    before = reset_cfg()
    ok, msg = commands._set_stage('AT-4","MedicineNumb":99')
    check("注入形状的关卡号被拒", (ok, "不合法" in msg), (False, True))
    check("被拒时配置没动", cfg_raw(), before)

    ok, msg = commands._set_stage("to-5")
    check("小写自动转大写后写入", ok, True)
    check("写进去的是大写",
          json.loads(cfg_raw())[SID]["SubConfigsInfo"]["UserData"][UID]["Info"]["Stage"],
          "TO-5")
    check("回报是人话，不是路径", msg, "刷取关卡：AT-4 → TO-5")
    check("写之前留了备份", len(backups()), 1)
    check("备份里是原来的内容", backups()[0].read_text(encoding="utf-8"), before)

    reset_cfg()
    ok, msg = commands._set_stage("AT-4")
    check("写成和现在一样的值算成功，不算 diff 报警", (ok, msg),
          (True, "已经是这个状态，无需改动"))
    check("没改动就不留备份", backups(), [])

    # Two users in the file: which one did the operator mean? The regex would hit
    # the first one silently.
    two = sample()
    two[SID]["SubConfigsInfo"]["UserData"]["another-uid"] = {"Info": {"Stage": "1-7"}}
    before = reset_cfg(two)
    ok, msg = commands._set_stage("CE-6")
    check("文件里有两处 Stage 时拒绝改，不挑一个下手",
          (ok, "预期恰好 1 处" in msg), (False, True))
    check("拒绝时文件没动", cfg_raw(), before)

    CFG.unlink()
    check("配置文件不存在时拒绝", commands._set_stage("1-7")[0], False)

    # ---------------------------------------------------------------- 数值范围

    print("\n[理智药和等待秒数的范围：越界必须拒，不许写进去让别人改回来]")
    for bad in (None, "很多", "3.5", [3]):
        check(f"理智药 {bad!r} 不是整数",
              (commands._set_medicine(bad)[0], "不是整数" in commands._set_medicine(bad)[1]),
              (False, True))
    for bad in (-1, 1000, 99999):
        check(f"理智药 {bad} 越界", commands._set_medicine(bad)[0], False)
    reset_cfg()
    check("理智药 0 合法（本来就是 0，报「无需改动」）",
          commands._set_medicine(0), (True, "已经是这个状态，无需改动"))
    reset_cfg()
    ok, msg = commands._set_medicine(3)
    check("理智药 3 写得进去", (ok, msg), (True, "理智药上限：0 个 → 3 个"))

    # AUTO-MAS's own schema declares ge=60 and silently clamps anything smaller.
    for bad in (0, 30, 59, 601, "六十"):
        check(f"等待秒数 {bad!r} 被拒", commands._set_wait_time(bad)[0], False)
    check("拒 59 秒时说清楚是 AUTO-MAS 的下限",
          "60" in commands._set_wait_time(59)[1], True)
    reset_cfg()
    check("等待 60 秒合法", commands._set_wait_time(60)[0], True)
    reset_cfg()
    ok, msg = commands._set_wait_time(600)
    check("等待 600 秒合法且回报是人话", (ok, msg),
          (True, "终末地启动后等待：60 秒 → 600 秒"))

    # docs/SILENT-FAILURES-AUDIT.md commands.py:315 - a backend that times out or errors
    # is up: editing the file then is undone from its memory while the phone hears success.
    print("\n[backend slow or erroring: stage / medicine / wait-time are refused, file untouched]")
    for label, exc in (("timeout", TimeoutError("timed out")),
                       ("HTTP 500", __import__("urllib.error").error.HTTPError("http://x", 500, "err", {}, None))):
        def broken(path, body=None, timeout=20, exc=exc):
            raise exc
        commands._mas = broken
        for what, call in (("stage", lambda: commands._set_stage("CE-6")),
                           ("medicine", lambda: commands._set_medicine(3)),
                           ("wait time", lambda: commands._set_wait_time(120))):
            before = reset_cfg()
            ok, msg = call()
            check(f"{label}: {what} not claimed", ok, False)
            check(f"{label}: {what} says the scheduler did not answer", "调度程序没应答" in msg, True)
            check(f"{label}: {what} file untouched, no backup", (cfg_raw() == before, backups()), (True, []))
    commands._mas = offline_mas

    print("\n[toggle_task 明确拒绝，不猜任务名]")
    ok, msg = commands._toggle_task("自动战斗", True)
    check("toggle_task 一律拒绝", (ok, "set_config" in msg), (False, True))

    # ---------------------------------------------------------------- 闸门 ③

    print("\n[闸门③ 结构化 diff：多改一个字段就整个放弃——826 唯一能被拦住的地方]")
    before = reset_cfg()

    ok, msg = commands._safe_rewrite(CFG, lambda raw: raw.replace('"Fixed"', '"Auto"'),
                                     expect_changed=2)
    check("只改了 1 处但预期 2 处，放弃", (ok, "和预期不符" in msg), (False, True))
    check("放弃时文件没动", cfg_raw(), before)

    ok, msg = commands._safe_rewrite(
        CFG, lambda raw: raw.replace('"AT-4"', '"1-7"').replace('"MedicineNumb": 0',
                                                                '"MedicineNumb": 99'),
        expect_changed=1)
    check("正则误伤了第二个字段，放弃", (ok, "改动 2" in msg), (False, True))
    check("误伤时理智药没被烧", cfg_raw(), before)

    def add_key(raw: str) -> str:
        d = json.loads(raw)
        d[SID]["Info"]["凭空造的"] = 1
        return json.dumps(d, ensure_ascii=False, indent=2)

    ok, msg = commands._safe_rewrite(CFG, add_key, expect_changed=1)
    check("凭空多出一个字段，放弃", (ok, "新增 1" in msg), (False, True))
    check("多字段时文件没动", cfg_raw(), before)

    def drop_key(raw: str) -> str:
        d = json.loads(raw)
        del d[SID]["Game"]["WaitTime"]
        return json.dumps(d, ensure_ascii=False, indent=2)

    ok, msg = commands._safe_rewrite(CFG, drop_key, expect_changed=0)
    check("少了一个字段，放弃", (ok, "删除 1" in msg), (False, True))
    check("少字段时文件没动", cfg_raw(), before)

    def boom(raw: str) -> str:
        raise ValueError("正则没匹配上")

    ok, msg = commands._safe_rewrite(CFG, boom, expect_changed=1)
    check("生成改动时抛异常，不碰盘", (ok, "生成改动失败" in msg), (False, True))
    check("抛异常时文件没动", cfg_raw(), before)

    ok, msg = commands._safe_rewrite(CFG, lambda raw: raw[:-3], expect_changed=1)
    check("改完不是合法 JSON，放弃", (ok, "JSON 非法" in msg), (False, True))
    check("非法 JSON 时文件没动", cfg_raw(), before)

    CFG.write_text("{这不是 JSON", encoding="utf-8")
    ok, msg = commands._safe_rewrite(CFG, lambda raw: raw, expect_changed=1)
    check("原文件就不是 JSON 时拒绝改（不许在坏文件上叠改动）",
          (ok, "不是合法 JSON" in msg), (False, True))

    before = reset_cfg()
    saved_write = commands.atomic_write_text

    def cannot_write(path, text, newline=None):
        raise OSError("磁盘满了")

    commands.atomic_write_text = cannot_write
    ok, msg = commands._safe_rewrite(CFG, lambda raw: raw.replace('"Fixed"', '"Auto"'),
                                     expect_changed=1)
    commands.atomic_write_text = saved_write
    check("写盘失败要回滚并说出来", (ok, "已回滚" in msg), (False, True))
    check("回滚后内容和原来一模一样", cfg_raw(), before)

    # ---------------------------------------------------------------- _flatten

    print("\n[_flatten：diff 的地基，漏掉一层就等于那一层没有闸门]")
    check("嵌套字典摊平成路径",
          commands._flatten({"a": {"b": 1}}), {"/a/b": 1})
    check("列表按下标摊平（两个下标互换必须被看见）",
          commands._flatten({"a": [10, 20]}), {"/a[0]": 10, "/a[1]": 20})
    check("列表里的字典也摊得到底",
          commands._flatten({"a": [{"b": True}]}), {"/a[0]/b": True})
    check("空字典摊出来是空", commands._flatten({}), {})
    check("None 也是一个值，不许被吞", commands._flatten({"a": None}), {"/a": None})
    a = commands._flatten({"x": [1, 2]})
    b = commands._flatten({"x": [2, 1]})
    check("列表顺序变了会被 diff 看见",
          {k for k in a.keys() & b.keys() if a[k] != b[k]}, {"/x[0]", "/x[1]"})

    # ---------------------------------------------------------------- 闸门 ④

    print("\n[闸门④ 回报要说人话：路径里的 uuid 不许出现在推送里]")
    check("等待秒数带单位",
          commands._humanize(f"/{SID}/Game/WaitTime", 60, 120),
          "终末地启动后等待：60 秒 → 120 秒")
    check("理智药带单位",
          commands._humanize(f"/{SID}/Info/MedicineNumb", 0, 3),
          "理智药上限：0 个 → 3 个")
    check("关卡不带单位",
          commands._humanize(f"/{SID}/Info/Stage", "AT-4", "TO-5"),
          "刷取关卡：AT-4 → TO-5")
    check("布尔值说开关，不说 True/False",
          commands._humanize("/x/TimeEnabled", True, False), "队列定时：开 → 关")
    check("没登记的字段退回字段名，不吐整条路径",
          commands._humanize(f"/{SID}/Info/SomethingNew", 1, 2),
          "SomethingNew：1 → 2")
    for field in ("Stage", "MedicineNumb", "WaitTime", "Annihilation",
                  "TimeEnabled", "Enabled", "RunTimesLimit", "StageMode"):
        line = commands._humanize(f"/{SID}/Info/{field}", 1, 2)
        check(f"{field} 的回报里没有 uuid", SID in line, False)

    # ---------------------------------------------------------------- set_config

    print("\n[set_config：读现值、路径必须已存在、写完回读——826 缺的就是这三条]")

    class FakeMas:
        """The AUTO-MAS backend, in memory. Records every call so «没写盘» is provable."""

        def __init__(self, *, honour_writes=True):
            self.calls: list[tuple[str, dict]] = []
            self.honour_writes = honour_writes
            self.scripts = {SID: {"Info": {"Name": "MAA"}}}
            self.users = {SID: {UID: {"Info": {"Stage": "AT-4", "MedicineNumb": 0}}}}

        def __call__(self, path, body=None, timeout=20):
            body = body or {}
            self.calls.append((path, body))
            if path == "/api/scripts/get":
                return {"data": self.scripts}
            if path == "/api/scripts/user/get":
                return {"data": self.users.get(body["scriptId"], {})}
            if path == "/api/scripts/user/update":
                if self.honour_writes:
                    self._merge(self.users[body["scriptId"]][body["userId"]],
                                body["data"])
                return {"status": "success"}
            if path == "/api/dispatch/start":
                return {"status": "success"}
            raise AssertionError(f"测试没准备这个端点: {path}")

        def _merge(self, dst, src):
            for k, v in src.items():
                if isinstance(v, dict) and isinstance(dst.get(k), dict):
                    self._merge(dst[k], v)
                else:
                    dst[k] = v

        def wrote(self):
            return [c for c in self.calls if c[0] == "/api/scripts/user/update"]

    def with_mas(fake, fn):
        saved, commands._mas = commands._mas, fake
        try:
            return fn()
        finally:
            commands._mas = saved

    check("缺 script/path 就拒",
          with_mas(FakeMas(), lambda: commands._set_config({"script": "MAA"}))[0],
          False)
    check("缺 value 就拒（不许把「没给」当成 None 写进去）",
          with_mas(FakeMas(),
                   lambda: commands._set_config({"script": "MAA", "path": "Info.Stage"}))[1],
          "set_config 需要 value")

    f = FakeMas()
    ok, msg = with_mas(f, lambda: commands._set_config(
        {"script": "MAA", "path": "Info.凭空造的", "value": 1}))
    check("路径不存在就拒（说清中继不会自己新建）", (ok, "已拒绝" in msg and "不会自己新建" in msg), (False, True))
    check("拒绝时一次写请求都没发出去", f.wrote(), [])

    f = FakeMas()
    ok, msg = with_mas(f, lambda: commands._set_config(
        {"script": "没这个脚本", "path": "Info.Stage", "value": "1-7"}))
    check("脚本不存在就拒", (ok, "找不到脚本" in msg), (False, True))
    check("找不到脚本时不写", f.wrote(), [])

    f = FakeMas()
    ok, msg = with_mas(f, lambda: commands._set_config(
        {"script": "MAA", "path": "Info.Stage", "value": "AT-4"}))
    check("值本来就一样：算成功且不写", (ok, f.wrote()), (True, []))

    f = FakeMas()
    ok, msg = with_mas(f, lambda: commands._set_config(
        {"script": "maa", "path": "Info.Stage", "value": "1-7"}))
    check("脚本名大小写不敏感，改得动", ok, True)
    check("回报带上「原值 → 新值」", msg, "maa 的 Info.Stage：'AT-4' → '1-7'")
    check("确实只写了一次", len(f.wrote()), 1)
    check("写的是嵌套结构，不是拍平的键",
          f.wrote()[0][1]["data"], {"Info": {"Stage": "1-7"}})

    f = FakeMas(honour_writes=False)
    ok, msg = with_mas(f, lambda: commands._set_config(
        {"script": "MAA", "path": "Info.Stage", "value": "1-7"}))
    check("写了但回读还是老值：必须报失败，不许报绿",
          (ok, "写了但没生效" in msg), (False, True))

    print("\n[后端在：关卡 / 理智药 / 等待秒数走调度程序，不碰文件（2026-09-30 早班停用被内存写回盖掉的同一个坑）]")
    MAAEND_SID = "3e5d0000-0000-0000-0000-0000000maaend"

    class BackendMas(FakeMas):
        """FakeMas plus the script-level endpoints and AUTO-MAS's failure shape."""

        def __init__(self, *, honour_writes=True, refuse=None):
            super().__init__(honour_writes=honour_writes)
            self.refuse = refuse          # a message: updates answer HTTP 200 + code 500
            self.scripts[MAAEND_SID] = {"Info": {"Name": "MaaEnd"},
                                        "Game": {"WaitTime": 60, "Path": "D:/x"},
                                        "Run": {"RunTimesLimit": 3}}

        def __call__(self, path, body=None, timeout=20):
            if self.refuse and path in ("/api/scripts/update", "/api/scripts/user/update"):
                self.calls.append((path, body or {}))
                return {"code": 500, "status": "error", "message": self.refuse}
            if path == "/api/scripts/get":
                self.calls.append((path, body or {}))
                return {"code": 200, "data": json.loads(json.dumps(self.scripts))}
            if path == "/api/scripts/update":
                self.calls.append((path, body))
                if self.honour_writes:
                    self._merge(self.scripts[body["scriptId"]], body["data"])
                return {"code": 200, "status": "success"}
            return super().__call__(path, body, timeout)

        def script_writes(self):
            return [c for c in self.calls if c[0] == "/api/scripts/update"]

    before = reset_cfg()
    b = BackendMas()
    ok, msg = with_mas(b, lambda: commands._set_stage("to-5"))
    check("关卡：后端在时成功", ok, True)
    check("关卡：写的是 MAA 用户的 Info.Stage",
          [c[1] for c in b.wrote()],
          [{"scriptId": SID, "userId": UID, "data": {"Info": {"Stage": "TO-5"}}}])
    check("关卡：调度程序里现在是 TO-5", b.users[SID][UID]["Info"]["Stage"], "TO-5")
    check("关卡：回报是人话并说调度程序已确认", msg, "刷取关卡：AT-4 → TO-5（调度程序已确认）")
    check("关卡：配置文件一个字节没动", cfg_raw(), before)
    check("关卡：没留 ScriptConfig 备份", backups(), [])

    b = BackendMas()
    ok, msg = with_mas(b, lambda: commands._set_stage("AT-4"))
    check("关卡：和现在一样 → 成功且一次都不写", (ok, msg, b.wrote()),
          (True, "已经是这个状态，无需改动", []))

    before = reset_cfg()
    b = BackendMas()
    ok, msg = with_mas(b, lambda: commands._set_medicine(3))
    check("理智药：后端在时成功", (ok, msg), (True, "理智药上限：0 个 → 3 个（调度程序已确认）"))
    check("理智药：写的是 Info.MedicineNumb",
          [c[1]["data"] for c in b.wrote()], [{"Info": {"MedicineNumb": 3}}])
    check("理智药：配置文件没动、没备份", (cfg_raw(), backups()), (before, []))

    before = reset_cfg()
    b = BackendMas()
    ok, msg = with_mas(b, lambda: commands._set_wait_time(120))
    check("等待秒数：后端在时成功", (ok, msg), (True, "终末地启动后等待：60 秒 → 120 秒（调度程序已确认）"))
    check("等待秒数：只发 MaaEnd 脚本的 Game.WaitTime 这一叶",
          [c[1] for c in b.script_writes()],
          [{"scriptId": MAAEND_SID, "data": {"Game": {"WaitTime": 120}}}])
    check("等待秒数：Game 其余的键还在（合并，不是整组替换）",
          b.scripts[MAAEND_SID]["Game"], {"WaitTime": 120, "Path": "D:/x"})
    check("等待秒数：没碰用户那一层", b.wrote(), [])
    check("等待秒数：配置文件没动、没备份", (cfg_raw(), backups()), (before, []))

    b = BackendMas()
    ok, msg = with_mas(b, lambda: commands._set_wait_time(60))
    check("等待秒数：和现在一样 → 成功且不写", (ok, msg, b.script_writes()),
          (True, "已经是这个状态，无需改动", []))

    b = BackendMas()
    del b.scripts[MAAEND_SID]["Game"]["WaitTime"]
    ok, msg = with_mas(b, lambda: commands._set_wait_time(120))
    check("等待秒数：调度程序里没有这一项 → 拒绝，不新建",
          (ok, "已拒绝" in msg and "不会自己新建" in msg, b.script_writes()), (False, True, []))

    b = BackendMas()
    del b.scripts[MAAEND_SID]
    ok, msg = with_mas(b, lambda: commands._set_wait_time(120))
    check("等待秒数：没有 MaaEnd 脚本 → 失败，不退回写文件",
          (ok, "MaaEnd" in msg, cfg_raw() == before, backups()), (False, True, True, []))

    print("\n[后端在但没生效 / 拒收：报失败，绝不退回去写文件]")
    for label, fn in (("关卡", lambda: commands._set_stage("TO-5")),
                      ("理智药", lambda: commands._set_medicine(5)),
                      ("等待秒数", lambda: commands._set_wait_time(200))):
        before = reset_cfg()
        ok, msg = with_mas(BackendMas(honour_writes=False), fn)
        check(f"{label}：写了读出来还是老值 → 失败", (ok, "写了但没生效" in msg), (False, True))
        check(f"{label}：没生效时配置文件没动、没备份", (cfg_raw(), backups()), (before, []))
        busy = "脚本 MaaEnd 正在运行, 无法更新配置项"
        ok, msg = with_mas(BackendMas(refuse=busy), fn)
        check(f"{label}：回复体 code=500 → 失败且原话带回", (ok, busy in msg), (False, True))
        check(f"{label}：拒收时配置文件没动、没备份", (cfg_raw(), backups()), (before, []))

    before = reset_cfg()
    b = BackendMas()
    b.scripts = {}
    ok, msg = with_mas(b, lambda: commands._set_stage("TO-5"))
    check("关卡：后端在但找不到 MAA → 失败，不退回写文件",
          (ok, "找不到脚本" in msg, cfg_raw(), backups()), (False, True, before, []))

    print("\n[后端不在（连不上）：走原来的文件路]")
    from urllib.error import URLError

    def refused(path, body=None, timeout=20):
        raise URLError(ConnectionRefusedError(61, "Connection refused"))

    reset_cfg()
    ok, msg = with_mas(refused, lambda: commands._set_stage("TO-5"))
    check("关卡：连不上 → 改文件", (ok, msg, len(backups())), (True, "刷取关卡：AT-4 → TO-5", 1))
    reset_cfg()
    ok, msg = with_mas(refused, lambda: commands._set_wait_time(90))
    check("等待秒数：连不上 → 改文件", (ok, msg), (True, "终末地启动后等待：60 秒 → 90 秒"))
    check("等待秒数：文件里真的是 90", json.loads(cfg_raw())[SID]["Game"]["WaitTime"], 90)

    print("\n[set_config 同样认回复体里的 code]")
    f = BackendMas(refuse="配置被锁")
    ok, msg = with_mas(f, lambda: commands._set_config(
        {"script": "MAA", "path": "Info.Stage", "value": "1-7"}))
    check("set_config：code=500 → 失败且带原话", (ok, "配置被锁" in msg), (False, True))

    print("\n[_dig / _nest：路径解析本身]")
    check("_dig 取得到嵌套值",
          commands._dig({"Info": {"Stage": "AT-4"}}, "Info.Stage"), "AT-4")
    for bad in ("Info.Nope", "Nope.Stage", "Info.Stage.More"):
        try:
            commands._dig({"Info": {"Stage": "AT-4"}}, bad)
            check(f"_dig 对 {bad} 应该抛 KeyError", "没抛", "KeyError")
        except KeyError:
            check(f"_dig 对不存在的 {bad} 抛 KeyError", True, True)
    check("_nest 造出嵌套写入体",
          commands._nest("Task.IfFight", True), {"Task": {"IfFight": True}})
    check("_nest 单层也行", commands._nest("Stage", "1-7"), {"Stage": "1-7"})

    # ---------------------------------------------------------------- skip_today

    print("\n[skip_today：过期的指令不许生效，老队列名要认得]")
    today = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    # The dispatch sweep above already ran skip_today once; start from a clean slate.
    StateStore(STATE).pop("queues", f"skip_day:{today}")
    ok, msg = commands._skip_today("早班", "2020-01-01")
    check("指定日期已经过去：拒绝，别跳掉没人要跳的那天",
          (ok, "过期" in msg), (False, True))
    check("过期指令没写进状态",
          StateStore(STATE).get("queues", f"skip_day:{today}"), None)

    ok, msg = commands._skip_today("新队列")
    check("老队列名映射成现名", ok, True)
    check("状态里存的是现名",
          StateStore(STATE).get("queues", f"skip_day:{today}"), "早班")
    ok, msg = commands._skip_today("晚班", today)
    check("今天已跳过别的队列：两个都存下，原来的不许被换掉（2026-09-30）",
          (ok, StateStore(STATE).get("queues", f"skip_day:{today}")),
          (True, ["早班", "晚班"]))
    ok, msg = commands._skip_today("早班", today)
    check("同一个队列再跳一次照样成功，不重复存",
          (ok, "已经" in msg, StateStore(STATE).get("queues", f"skip_day:{today}")),
          (True, True, ["早班", "晚班"]))
    ok, msg = modes.unskip(STATE, None, "早班")
    check("取消其中一个：只删它，另一个还在",
          (ok, StateStore(STATE).get("queues", f"skip_day:{today}")), (True, "晚班"))
    StateStore(STATE).pop("queues", f"skip_day:{today}")
    ok, _ = commands._skip_today("晚班", today)
    check("带上今天的日期照样生效",
          StateStore(STATE).get("queues", f"skip_day:{today}"), "晚班")
    ok, msg = modes.unskip(STATE, None, "早班")
    check("取消没跳过的队列：说出今天跳过的是哪个", (ok, "晚班" in msg), (False, True))
    StateStore(STATE).pop("queues", f"skip_day:{today}")

    # ---------------------------------------------------------------- 队列进出

    print("\n[skip a script in a queue for today: only Schedule.Days changes, and it goes back verbatim]")
    ALL_DAYS = list(commands.WEEKDAYS)
    TODAY = commands.WEEKDAYS[datetime.now(tz=SERVER_TZ).weekday()]

    class FakeQueueMas(FakeMas):
        def __init__(self):
            super().__init__()
            self.qid = "queue-0001"
            # OK-WW exists as a script but is not in this queue - the "nothing to
            # skip" case.
            self.scripts["s-okww"] = {"Info": {"Name": "OK-WW"}}
            self.queues = {self.qid: {"Info": {"Name": "早班"}}}
            self.items = {"u1": {"Info": {"ScriptId": "s-endfield"}, "Schedule": {"Days": list(ALL_DAYS)}},
                          "u2": {"Info": {"ScriptId": SID}, "Schedule": {"Days": list(ALL_DAYS)}},
                          "u3": {"Info": {"ScriptId": "s-wuwa"}}}
            self.order = ["u1", "u2", "u3"]
            self.writes = []

        def __call__(self, path, body=None, timeout=20):
            body = body or {}
            if path == "/api/queue/get":
                self.calls.append((path, body))
                return {"data": self.queues}
            if path == "/api/queue/item/get":
                self.calls.append((path, body))
                return {"index": [{"uid": u} for u in self.order], "data": json.loads(json.dumps(self.items))}
            if path in ("/api/queue/item/delete", "/api/queue/item/add", "/api/queue/item/order"):
                raise AssertionError(f"a today-only skip must not call {path}")
            if path == "/api/queue/item/update":
                self.writes.append(body["data"])
                item = self.items[body["queueItemId"]]
                for sec, val in body["data"].items():
                    item.setdefault(sec, {}).update(val)
                return {"status": "success"}
            return super().__call__(path, body, timeout)

    q = FakeQueueMas()
    rec = with_mas(q, lambda: commands.skip_script_in_queue("早班", "MAA"))
    check("the record keeps the item, its position and its original days",
          rec and (rec["queueItemId"], rec["position"], rec["days"]), ("u2", 1, ALL_DAYS))
    check("the item is still in the queue", q.order, ["u1", "u2", "u3"])
    check("only today left its days", q.items["u2"]["Schedule"]["Days"], [d for d in ALL_DAYS if d != TODAY])
    check("only Schedule was sent (no Info, so AUTO-MAS's running-queue guard does not refuse it)",
          [list(w) for w in q.writes], [["Schedule"]])
    check("the other items are untouched", q.items["u1"]["Schedule"]["Days"], ALL_DAYS)
    check("the record says which server day it was made on",
          rec and rec.get("day"), datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
    check("a second skip the same day: None, so the trimmed list is never saved as the original",
          with_mas(q, lambda: commands.skip_script_in_queue("早班", "MAA")), None)
    ok = with_mas(q, lambda: commands.restore_script_in_queue(rec))
    check("restore succeeds", ok, True)
    check("the original days are back verbatim", q.items["u2"]["Schedule"]["Days"], ALL_DAYS)
    check("restoring again is a no-op success", with_mas(q, lambda: commands.restore_script_in_queue(rec)), True)
    check("…and writes nothing more", len(q.writes), 2)

    q4 = FakeQueueMas()
    q4.items["u3"]["Info"]["ScriptId"] = "s-okww"      # an item that never set Schedule.Days runs every day
    rec4 = with_mas(q4, lambda: commands.skip_script_in_queue("早班", "OK-WW"))
    check("no Schedule.Days means every day; today is dropped from all seven",
          (rec4 and rec4["days"], q4.items["u3"]["Schedule"]["Days"]), (ALL_DAYS, [d for d in ALL_DAYS if d != TODAY]))

    q5 = FakeQueueMas()
    q5.items["u2"]["Schedule"]["Days"] = [d for d in ALL_DAYS if d != TODAY]
    check("the user's own days already leave out today: None, nothing written",
          (with_mas(q5, lambda: commands.skip_script_in_queue("早班", "MAA")), q5.writes), (None, []))

    class StuckQueueMas(FakeQueueMas):
        """AUTO-MAS accepts item/update but the days never change."""

        def __call__(self, path, body=None, timeout=20):
            if path == "/api/queue/item/update":
                self.writes.append(body["data"])
                return {"status": "success"}            # accepted, not applied
            return super().__call__(path, body, timeout)

    import logging
    _warned = []

    class _Grab(logging.Handler):
        def emit(self, record):
            _warned.append((record.levelno, record.getMessage()))

    _h = _Grab()
    commands.log.addHandler(_h)
    q3 = StuckQueueMas()
    try:
        with_mas(q3, lambda: commands.skip_script_in_queue("早班", "MAA"))
        raised = ""
    except RuntimeError as exc:
        raised = str(exc)
    check("skip not applied on read-back: raises, so the caller reports it", TODAY in raised, True)
    q3.items["u2"]["Schedule"]["Days"] = [d for d in ALL_DAYS if d != TODAY]
    ok3 = with_mas(q3, lambda: commands.restore_script_in_queue(rec))
    check("restore not applied on read-back: False (record kept, retried)", ok3, False)
    check("…and a WARNING (to the group) naming the queue and the script",
          [lv for lv, m in _warned if "没能把 MAA 的运行日改回去" in m and "早班" in m], [logging.WARNING])
    _warned.clear()
    legacy = {"queue": "早班", "queueId": "queue-0001", "script": "MAA", "scriptId": SID, "position": 1, "day": "2026-10-10"}
    check("a record from the item/delete days: dropped (True) ...",
          with_mas(FakeQueueMas(), lambda: commands.restore_script_in_queue(legacy)), True)
    check("... with a WARNING saying our side adds the item back",
          [lv for lv, m in _warned if "把它加回" in m and "整项删掉" in m], [logging.WARNING])
    _warned.clear()
    q6 = FakeQueueMas()
    q6.order.remove("u2")
    check("the item is gone from the queue: False, with a WARNING",
          (with_mas(q6, lambda: commands.restore_script_in_queue(rec)),
           [lv for lv, m in _warned if "找不到 MAA" in m]), (False, [logging.WARNING]))
    commands.log.removeHandler(_h)

    q2 = FakeQueueMas()
    check("the script is not in the queue at all: None, no raise",
          with_mas(q2, lambda: commands.skip_script_in_queue("早班", "OK-WW")), None)
    check("None leaves the queue untouched", q2.writes, [])

    print("\n[单跑一个脚本：不许因为找不到就去派发整条队列]")
    f = FakeMas()
    ok, msg = with_mas(f, lambda: commands.run_script("MAA"))
    check("找得到就单独派发", (ok, "单独开跑" in msg), (True, True))
    check("派发的是脚本 id、模式 AutoProxy（调度程序 11-16 起的格式：不进队列的「-」下挂这一个脚本）",
          [c[1] for c in f.calls if c[0] == "/api/dispatch/start"],
          [{"mode": "AutoProxy", "tasks": {"0": {"uid": "-", "children": {"0": {"uid": SID}}}}}])
    check("……请求体严格合调度程序的 TaskCreateIn（多一个键、少一个键、编号断开都会被它 422）",
          [_task_create_in_problems(c[1]) for c in f.calls if c[0] == "/api/dispatch/start"], [[]])
    check("……这条规矩认得出旧格式（{taskId, mode} 就是 11-17 10:05 被 422 的那份）",
          bool(_task_create_in_problems({"taskId": SID, "mode": "AutoProxy"})), True)
    f = FakeMas()
    ok, msg = with_mas(f, lambda: commands.run_script("终末地"))
    check("找不到脚本就明说，且什么也不派发",
          (ok, [c for c in f.calls if c[0] == "/api/dispatch/start"]), (False, []))

    print("\n[run_now：接口挂了要说人话，不许静默]")
    ok, msg = with_mas(offline_mas, lambda: commands._run_now("早班"))
    check("拿不到队列列表时明确失败", (ok, "取不到队列列表" in msg), (False, True))

    class NoSuchQueueMas(FakeMas):
        def __call__(self, path, body=None, timeout=20):
            if path == "/api/queue/get":
                return {"data": {"q1": {"Info": {"Name": "早班"}}}}
            return super().__call__(path, body, timeout)

    ok, msg = with_mas(NoSuchQueueMas(), lambda: commands._run_now("不存在的班"))
    check("队列名不存在时把现有的列出来（人才知道该按哪个）",
          (ok, "早班" in msg), (False, True))

    print("\n[派队列：调度程序 11-16 起的格式，顶层 uid 就是队列、不挂子项（整条队列按序跑）]")
    q = NoSuchQueueMas()
    ok, msg = with_mas(q, lambda: commands._run_now("早班"))
    starts = [c[1] for c in q.calls if c[0] == "/api/dispatch/start"]
    check("派队列成功", (ok, "已开始跑" in msg), (True, True))
    check("派的是这条队列", starts, [{"mode": "AutoProxy", "tasks": {"0": {"uid": "q1"}}}])
    check("……请求体严格合 TaskCreateIn", [_task_create_in_problems(b) for b in starts], [[]])

    print("\n[调度程序回 422（不认派发的写法）：说人话，不把 HTTP 原话甩给人（11-17 10:05 那次）]")

    class Refuses422(NoSuchQueueMas):
        def __call__(self, path, body=None, timeout=20):
            if path == "/api/dispatch/start":
                self.calls.append((path, body))
                raise urllib.error.HTTPError(path, 422, "Unprocessable Entity", {}, None)
            return super().__call__(path, body, timeout)

    for what, fn in (("单派脚本", lambda: commands.run_script("MAA")), ("派队列", lambda: commands._run_now("早班"))):
        ok, msg = with_mas(Refuses422(), fn)
        check(f"{what}：422 判失败，说是调度程序不认这次派发的写法", (ok, commands.START_SHAPE_REFUSED in msg), (False, True))
        check(f"{what}：不带英文原话", ("Unprocessable" in msg, "HTTP Error" in msg), (False, False))
    check("这句白话本身合文案规矩", texts.plain(commands.START_SHAPE_REFUSED), [])
    ok, msg = with_mas(offline_mas, lambda: commands.run_script("MAA"))
    check("别的错（连不上）照旧带原因，不说成 422", (ok, commands.START_SHAPE_REFUSED in msg), (False, False))
    check("dispatch_body 只认一个：脚本或队列", _raises(lambda: commands.dispatch_body()), True)
    check("……两个都给也不行", _raises(lambda: commands.dispatch_body(script_id="a", queue_id="b")), True)

    print("\n[apply_command 永远不抛：抛出去就没人回报了]")

    def explode(*a, **k):
        raise RuntimeError("底下炸了")

    saved, commands._set_stage = commands._set_stage, explode
    ok, msg = commands.apply_command({"action": "set_stage", "value": "1-7",
                                      "confirmed": True})
    commands._set_stage = saved
    check("底层抛异常也被兜住并回报", (ok, "执行出错" in msg), (False, True))

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_mailbox_close_windows():
    """Mailbox.close() cuts the held stream at once, on macOS and on Windows."""
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ark_relay.features import phone
    from ark_relay.features import phone as phone_mailbox

    KEEPALIVE = 5.0          # seconds between keepalive lines (ntfy.sh: 45 s)
    LIMIT = 2.5              # close() and the listener's exit must each take well under KEEPALIVE

    stopping = threading.Event()
    held = threading.Event()           # the server has sent the headers and the open line

    class Stream(BaseHTTPRequestHandler):
        """GET /<topic>/json?...: what ntfy sends a subscriber - an open line, then a
    keepalive every KEEPALIVE seconds - until the client goes away."""

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.end_headers()
            try:
                self._line("open")
                held.set()
                while not stopping.wait(KEEPALIVE):
                    self._line("keepalive")
            except OSError:          # the client shut the socket down: done
                return

        def _line(self, event):
            body = {"id": f"k{time.time_ns()}", "time": int(time.time()), "event": event,
                    "topic": self.path.split("/")[1]}
            self.wfile.write((json.dumps(body) + "\n").encode("utf-8"))
            self.wfile.flush()

        def log_message(self, *a):   # no per-request lines on stderr
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stream)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    # Mailbox reads NTFY from mailbox.py; phone keeps the re-exported name in step.
    phone.NTFY = phone_mailbox.NTFY = f"http://127.0.0.1:{srv.server_address[1]}"

    t0 = time.time()
    try:
        print(f"[a local stream server on {phone.NTFY}, keepalive every {KEEPALIVE:.0f} s]")
        box = phone.Mailbox("close-test", "8964", tmpdir())
        stop = threading.Event()
        listener = threading.Thread(target=box.listen, args=(lambda body: None, stop.is_set),
                                    daemon=True)
        listener.start()
        check("the server holds the stream", held.wait(5), True)
        until = time.time() + 5
        while not box.connected and time.time() < until:
            time.sleep(0.01)
        check("the mailbox says it is connected", box.connected, True)
        time.sleep(0.3)              # the listener is now blocked reading the next line

        # SvcStop: the stop flag first, then close().
        stop.set()
        t = time.time()
        box.close()
        took = time.time() - t
        check(f"Mailbox.close() returned in under {LIMIT:.0f} s (keepalive every {KEEPALIVE:.0f} s)",
              took < LIMIT or round(took, 2), True)
        listener.join(LIMIT)
        check(f"the listener thread ended within {LIMIT:.0f} s after it", listener.is_alive(), False)
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        fails.append(type(exc).__name__)
    finally:
        stopping.set()
        srv.shutdown()
        srv.server_close()
        print(f"  ({time.time() - t0:.1f} s)")

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_payload_roundtrip():
    """A held failure survives a relay restart through pending.json. Everything the
alert wording depends on has to survive with it - the relay now restarts itself
for every selfupdate, so this path runs far more often than it used to.
    """
    from datetime import datetime

    from ark_relay.core.config import RunRecord, SERVER_TZ
    from ark_relay.core.collector import record_to_payload, payload_to_record


    T0 = datetime(2026, 8, 21, 21, 30, tzinfo=SERVER_TZ)
    T1 = datetime(2026, 8, 21, 22, 15, tzinfo=SERVER_TZ)

    def rec(**kw):
        base = dict(run_id="2026-08-21/arknights/21-30-00", script="MAA",
                    user="arknights", started=T0, finished=T1, ok=False,
                    failed_tasks=["协议空间"], raw={"sanity": 6})
        base.update(kw)
        return RunRecord(**base)

    print("[an untrustworthy duration must stay untrustworthy]")
    # The filename is on a UTC+4 clock, so a run with no timestamped log has times
    # that are hours off. duration_known=False is what stops the alert presenting
    # that as fact - and it used to be dropped on the way to disk.
    back = payload_to_record(record_to_payload(rec(duration_known=False)))
    check("duration_known", back.duration_known, False)

    print("\n[a trustworthy one stays trustworthy]")
    check("duration_known", payload_to_record(record_to_payload(rec())).duration_known, True)

    print("\n[payloads written before this field existed]")
    check("defaults to True", payload_to_record({
        "run_id": "z", "script": "MAA", "started": T0.isoformat(),
        "finished": T1.isoformat(), "ok": False}).duration_known, True)

    print("\n[everything else the alert needs]")
    back = payload_to_record(record_to_payload(rec()))
    for field in ("run_id", "script", "user", "started", "finished", "ok",
                  "failed_tasks", "raw"):
        check(field, getattr(back, field), getattr(rec(), field))
    check("duration_min", back.duration_min, 45)
    check("sanity", back.sanity, 6)


def _part_test_windows():
    """Records inside a marked test window stay out of the daily report's rows."""
    import json

    from ark_relay.core import ledger as core

    FIX = fx_dir(Path(__file__), "fixtures") / "ledger-2026-09-14" / "ledger.jsonl"
    entries = [json.loads(x) for x in FIX.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("样本 16 条", len(entries), 16)

    print("[真实账本 + 标记的测试窗口：窗口里的六条收起，其余全是正常行]")
    windows = [{"since": "2026-09-14T12:50:00+08:00", "until": "2026-09-14T13:50:00+08:00", "what": "MaaEnd"}]
    queue, tests = core.split_test(entries, windows)
    check("正常 10 条", len(queue), 10)
    check("测试 6 条", [m["run_id"].rsplit("/", 1)[-1] for m in tests],
          ["MaaEnd-08-57-04", "MaaEnd-09-03-54", "MaaEnd-09-06-20", "MaaEnd-09-08-10", "MaaEnd-09-37-59", "MaaEnd-09-43-32"])
    check("队列里的重试照旧是正常行", any(e["run_id"].endswith("MaaEnd-07-20-27") for e in queue), True)

    print("\n[没有标记窗口：手动跑的也是正常行（版本更新后的手动重跑必须进日报）]")
    q2, t2 = core.split_test(entries, [])
    check("全部是正常行", (len(q2), t2), (16, []))
    q3, t3 = core.split_test(entries, [{"since": "bad"}])
    check("坏窗口当没有", (len(q3), t3), (16, []))

    print("\n[窗口没关（until 为空）：从 since 起全算测试——所以测完必须 test-off]")
    q4, t4 = core.split_test(entries, [{"since": "2026-09-14T12:50:00+08:00", "until": None}])
    check("12:50 以后的全收起", len(t4), 6)

    print("\n[日报只列正常的，测试那几趟不成行；失败行按日报白名单也不进日报]")
    title, body = core.format_daily("2026-09-14", queue)
    check("没有测试窗口里的 13:44 那趟", "13:44→13:47" in body, False)
    check("早班的终末地还在", "终末地" in body, True)
    t_all, b_all = core.format_daily("2026-09-14", entries)
    check("不标记的话测试窗口里的成功趟（13:44）会出现", "13:44→13:47" in b_all, True)
    check("失败趟（12:58）无论标不标窗口都不进日报", "12:58→13:03" in b_all, False)

    print("\n[AUTO-MAS 自己没拉起模拟器的那一秒不成行（10:51 那条）]")
    check("旧记录里 transitional 还是 False", next(e for e in entries if e["run_id"].endswith("06-51-56"))["transitional"], False)
    check("日报里没有「模拟器启动失败」", "模拟器启动失败" in body, False)
    check("也没有那条 10:51 时长未知", "10:51　时长未知" in body, False)
    check("标题不因它算失败", "失败" in title, False)


def _part_heartbeat_main():
    """心跳：有人看才跳、看了立刻跳（刚跳过就不重跳）、停服务发 bye、今天发得多了就放慢。不碰网络。"""
    import threading
    import time

    from ark_relay.features import phone

    def wait_for(pred, limit=10.0):
        """Poll until pred() holds or `limit` seconds pass. A fixed 0.2 s sleep went red on a
    loaded Windows runner (relay-windows runs 38391031443 and 38409766185, 2026-10-13: the
    beat thread had not woken yet); a beat that is due still lands at once here."""
        end = time.monotonic() + limit
        while not pred() and time.monotonic() < end:
            time.sleep(0.01)

    sent = []
    STATE = tmpdir()
    hb = phone.Heartbeat("t", STATE, post=lambda payload, title: sent.append(title))
    hb._slice_s = 0.02
    stop = {"v": False}
    th = threading.Thread(target=hb.loop, args=(lambda: stop["v"],), daemon=True)
    th.start()

    wait_for(lambda: sent)
    check("刚起来先报一次在线", sent, ["hb"])
    sent.clear()
    check("之后没人看就不跳了", sent, [])
    hb.watch()
    time.sleep(0.2)
    check("刚跳过（不到 HB_KICK_GAP）：说「我在看」不再多跳", sent, [])
    hb._last = time.time() - phone.HB_KICK_GAP - 1
    hb.watch()
    wait_for(lambda: sent)
    check("上一跳已经旧了：说「我在看」立刻跳", sent, ["hb"])
    check("计数落盘", hb.sent_today(), 2)
    check("有人看时的间隔", hb.interval(), phone.HEARTBEAT_SEC)

    hb.quota.add("state", phone.HB_FAST_UNTIL)
    check("今天发的总数过了快档线就放慢", hb.interval(), phone.HB_SLOW_SEC)

    stop["v"] = True
    th.join(5)
    check("线程 5 秒内退出", th.is_alive(), False)
    check("退出发 bye", sent[-1], "bye")

    # 发不出去不炸
    bad = phone.Heartbeat("t", STATE, post=lambda *_: (_ for _ in ()).throw(OSError("net")))
    check("post 失败返回 False 不抛", bad.beat(), False)

    # loop() run on this thread as well: the coverage gate (changed_covered.py) does
    # not trace the thread above, so without this it counts loop() as never run.
    direct_sent = []
    direct = phone.Heartbeat("t", tmpdir(), post=lambda payload, title: direct_sent.append(title))
    direct.loop(lambda: True)
    check("loop() on the caller's thread: one beat in, bye out", direct_sent, ["hb", "bye"])


def _part_heartbeat_cos():
    """The heartbeat on COS too (the user, 10-03 00:12: the online verdict must not
rest on the mailbox's heartbeat alone).
    """
    import json
    import logging
    import threading
    import time
    import types
    import urllib.error

    from ark_relay.features import phone
    from ark_relay.features import phone as phone_cos_store, phone as phone_heartbeat, phone as phone_mailbox, phone as phone_quota
    from ark_relay.features.evidence import Cos

    TOPIC = "topic-abc"
    COS = Cos("AKIDtest", "secret", "ark-evidence-1", "ap-shanghai")


    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b""


    class FakeNet:
        """Records every COS request (url, method, body, headers); `fail` makes them raise."""

        def __init__(self):
            self.sent: list[tuple[str, str, bytes, dict]] = []
            self.fail: "Exception | None" = None

        def urlopen(self, req, timeout=None):
            self.sent.append((req.full_url, req.get_method(), req.data or b"",
                              {k.lower(): v for k, v in req.header_items()}))
            if self.fail is not None:
                raise self.fail
            return FakeResp()

        def bodies(self):
            return [json.loads(b) for _, _, b, _ in self.sent]


    net = FakeNet()
    fake_urllib = types.SimpleNamespace(
        request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=net.urlopen),
        error=urllib.error)
    # phone.py's network code lives in these sibling modules; each reads its own urllib.
    for _m in (phone_quota, phone_cos_store, phone_mailbox, phone_heartbeat):
        _m.urllib = fake_urllib


    class Logs(logging.Handler):
        def __init__(self):
            super().__init__()
            self.lines: list[str] = []
            self.warns: list[str] = []

        def emit(self, record):
            if record.levelno >= logging.INFO:
                self.lines.append(record.getMessage())
            if record.levelno >= logging.WARNING:
                self.warns.append(record.getMessage())


    logs = Logs()
    phone.log.addHandler(logs)
    phone.log.setLevel(logging.DEBUG)

    print("[对象名：和状态对象同一个哈希，后缀 .hb.json]")
    key = phone.hb_key(TOPIC)
    check("state_key 去掉 .json 换成 .hb.json", key, phone.state_key(TOPIC)[:-5] + ".hb.json")
    check("大小写、首尾空格不影响（和 state_key 一样）", phone.hb_key("  TOPIC-ABC \n"), key)

    print("\n[一跳：COS 和 ntfy 各一次]")
    posted: list[str] = []
    hb = phone.Heartbeat(TOPIC, tmpdir(), post=lambda payload, title: posted.append(title), cos=COS)
    t0 = int(time.time())
    check("ntfy 心跳照旧发出", hb.beat(), True)
    check("ntfy 收到一条 hb", posted, ["hb"])
    check("COS 一次 PUT", [m for _, m, _, _ in net.sent], ["PUT"])
    url, _, body, h = net.sent[0]
    check("PUT 到 hb_key", url, f"https://{COS.host}/{key}")
    check("公开读（App 没有 COS 密钥）", h.get("x-cos-acl"), "public-read")
    check("不许缓存（不然 App 读到旧心跳）", h.get("cache-control"), "no-store")
    check("带签名", h.get("authorization", "").startswith("q-sign-algorithm=sha1&q-ak=AKIDtest"), True)
    b = json.loads(body)
    check("at 是现在（秒）", t0 <= b["at"] <= int(time.time()), True)
    check("every = 当前 ntfy 心跳间隔", b["every"], phone.HEARTBEAT_SEC)
    check("cos_every = COS 心跳间隔 30 秒", b["cos_every"], phone.HB_COS_SEC)
    check("平时不带 bye", "bye" in b, False)

    print("\n[ntfy 发不出去：COS 照写]")
    net.sent.clear()
    bad = phone.Heartbeat(TOPIC, tmpdir(), post=lambda *_: (_ for _ in ()).throw(OSError("net")), cos=COS)
    check("ntfy 失败返回 False 不抛", bad.beat(), False)
    check("COS 还是写了一次", len(net.sent), 1)

    print("\n[ntfy 额度用完（42908）：ntfy 不再发，COS 照写，every 至少 5 分钟]")
    net.sent.clear()
    posted.clear()
    full = phone.Heartbeat(TOPIC, tmpdir(), post=lambda payload, title: posted.append(title), cos=COS)
    full.quota.mark_full()
    check("ntfy 不发（发了也是 429）", full.beat(), False)
    check("ntfy 一条没发", posted, [])
    check("COS 写了", len(net.sent), 1)
    check("every 至少 HB_SLOW_SEC（App 下次读在 8 分钟的续看）", net.bodies()[0]["every"], phone.HB_SLOW_SEC)
    full.quota.add("hb", phone.HB_SLOW_UNTIL)
    net.sent.clear()
    full.beat()
    check("额度用完且总数过了慢档线：every = HB_CRAWL_SEC", net.bodies()[0]["every"], phone.HB_CRAWL_SEC)

    print("\n[COS 失败：一行日志，ntfy 照发，不抛]")
    net.sent.clear()
    posted.clear()
    logs.lines.clear()
    net.fail = urllib.error.URLError("网断了")
    flaky = phone.Heartbeat(TOPIC, tmpdir(), post=lambda payload, title: posted.append(title), cos=COS)
    check("ntfy 心跳照旧发出", flaky.beat(), True)
    check("ntfy 收到 hb", posted, ["hb"])
    flaky.beat()
    flaky.beat()
    cos_lines = [l for l in logs.lines if "腾讯云 COS" in l]
    check("连失败三次只记一行", len(cos_lines), 1)
    check("那一行说了原因", "网断了" in (cos_lines or [""])[0], True)
    net.fail = urllib.error.HTTPError(f"https://{COS.host}/{key}", 403, "Forbidden", None, None)
    check("COS 回 403 也不抛", flaky.cos_beat(), False)
    net.fail = None
    logs.lines.clear()
    logs.warns.clear()
    check("恢复后写得进", flaky.cos_beat(), True)
    check("恢复记一行 INFO", [l.splitlines()[0].split("（")[0] for l in logs.lines if "腾讯云" in l],
          ["心跳又写得进腾讯云了"])
    check("……瞬态恢复无 WARNING", logs.warns, [])
    check("……the first reason on its second line", "网断了" in (logs.lines or [""])[-1], True)

    print("\n[停服务：ntfy 发 bye 之后，COS 写一次带 bye 的]")
    order: list[str] = []
    net.sent.clear()
    stopper = phone.Heartbeat(TOPIC, tmpdir(), post=lambda payload, title: order.append("ntfy:" + title), cos=COS)
    orig = net.urlopen
    net.urlopen = lambda req, timeout=None: (order.append("cos"), orig(req, timeout))[1]
    fake_urllib.request.urlopen = net.urlopen
    stopper.bye()
    check("先 ntfy bye，再 COS", order, ["ntfy:bye", "cos"])
    check("COS 的心跳带 bye", net.bodies()[-1].get("bye"), True)
    net.urlopen = orig
    fake_urllib.request.urlopen = orig
    net.sent.clear()
    broke = phone.Heartbeat(TOPIC, tmpdir(), post=lambda *_: (_ for _ in ()).throw(OSError("net")), cos=COS)
    broke.bye()
    check("ntfy bye 失败也照写 COS bye", net.bodies()[-1].get("bye"), True)

    print("\n[循环：有人看时每 30 秒写一次 COS；说「我在看」立刻写，哪怕 ntfy 不到点或额度停了]")
    net.sent.clear()
    posted.clear()
    lp = phone.Heartbeat(TOPIC, tmpdir(), post=lambda payload, title: posted.append(title), cos=COS)
    lp._slice_s = 0.01
    stop = {"v": False}
    th = threading.Thread(target=lp.loop, args=(lambda: stop["v"],), daemon=True)
    th.start()
    time.sleep(0.15)
    check("起来先跳一次：ntfy 一条、COS 一次", (posted, len(net.sent)), (["hb"], 1))
    lp.watch()
    time.sleep(0.15)
    check("刚跳过：ntfy 不重跳", posted, ["hb"])
    check("但 COS 立刻再写一次（App 几秒后来读）", len(net.sent), 2)
    # The loop sleeps up to HB_COS_SEC slices (0.3 s here) before it looks again.
    lp._cos_last = time.time() - phone.HB_COS_SEC - 1
    _until = time.time() + 5
    while len(net.sent) < 3 and time.time() < _until:
        time.sleep(0.05)
    check("COS 到 30 秒就再写，ntfy 不到点不发", (posted, len(net.sent) >= 3), (["hb"], True))
    lp.quota.mark_full()
    n = len(net.sent)
    lp.watch()
    time.sleep(0.15)
    check("额度停了：说「我在看」COS 照写，ntfy 不发", (posted, len(net.sent) > n), (["hb"], True))
    stop["v"] = True
    th.join(5)
    check("线程 5 秒内退出", th.is_alive(), False)
    check("退出时 COS 写 bye", net.bodies()[-1].get("bye"), True)

    print("\n[没配 COS：老样子，一个 COS 请求都没有]")
    net.sent.clear()
    posted.clear()
    plain = phone.Heartbeat(TOPIC, tmpdir(), post=lambda payload, title: posted.append(title))
    plain.beat()
    plain.bye()
    check("ntfy 照旧 hb、bye", posted, ["hb", "bye"])
    check("不碰 COS", net.sent, [])
    check("cos_beat 直接 False", plain.cos_beat(), False)


def _part_resources():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from ark_relay.features import resources

    print("[森空岛会话：没配 token 就是一句说明]")

    class NoTok:
        skland_token = ""

    check("没配", resources.skland_session(NoTok), {"错误": "没配森空岛 token"})

    print("\n[有 token：登录一次、找出两个游戏的账号，第二次直接复用]")
    from ark_relay.core import skland

    calls = {"login": 0}

    class Cred:
        cred, token = "c1", "t1"

    def fake_login(token, did=""):
        calls["login"] += 1
        return Cred()

    # Put the real functions back at the end: the coverage pass runs many test files in one
    # process, and a later file (test_skland, its part skland_api) must reach the real skland functions.
    _REAL = (skland.get_did, skland.login, skland.refresh, skland.bindings)
    skland.get_did, skland.login, skland.refresh = (lambda: "Bdev"), fake_login, (lambda c: c)
    skland.bindings = lambda c: [
        {"appCode": "endfield", "bindingList": [{"uid": "247481631", "channelMasterId": "1",
                                                  "roles": [{"roleId": "1234567890", "serverId": "1"}]}]},
        {"appCode": "arknights", "bindingList": [{"uid": "19237299", "channelMasterId": "1"}]},
    ]

    class Tok:
        skland_token = "sk-token"

    resources._session["sk"] = None
    got = resources.skland_session(Tok)
    check("会话齐全（终末地用 roles[] 的 roleId，不是 uid）", got, {"cred": "c1", "token": "t1", "dId": "Bdev", "uid": "19237299", "efRole": "1234567890", "efServer": "1"})
    resources.skland_session(Tok)
    check("只登录一次", calls["login"], 1)

    def boom(c):
        raise RuntimeError("HTTP Error 401")

    resources._session["sk"] = None
    skland.bindings = boom
    check("失败给原因", resources.skland_session(Tok)["错误"].startswith("RuntimeError: HTTP Error 401"), True)
    check("失败后不留半个会话", resources._session["sk"], None)

    print("\n[终末地角色这次没读到：过一阵重做会话，不一直缺（11-08 [D-04]）]")
    _saved_role, _saved_bind = skland.endfield_role, skland.bindings
    skland.bindings = lambda c: []
    def _ef_timeout(c):
        raise TimeoutError("timed out")
    skland.endfield_role = _ef_timeout
    resources._session["sk"] = None; resources._session.pop("ef_retry_at", None)
    got = resources.skland_session(Tok)
    check("先给缺角色的会话", "efRole" in got, False)
    skland.endfield_role = lambda c: ("999", "1")
    check("没到重试时间：还用旧的", "efRole" in resources.skland_session(Tok), False)
    resources._session["ef_retry_at"] = 0
    check("到点了重做：角色补上", resources.skland_session(Tok).get("efRole"), "999")
    skland.endfield_role, skland.bindings = _saved_role, _saved_bind
    resources._session["sk"] = None

    print("\n[森空岛给了不止一个终末地角色：不读，报群]")
    import inspect
    import logging
    import time
    from _parts import fx_dir, tmpdir
    from ark_relay.features import errwatch
    from ark_relay.core import texts

    class Group:
        def __init__(self):
            self.sent = []

        def send(self, title, body, *, alert=False, daily=False):
            self.sent.append((title, body, alert))
            return []

    grp = Group()
    takes = inspect.signature(errwatch.ErrorKindAlert.__init__).parameters
    hw = errwatch.ErrorKindAlert(grp, lambda: False, tmpdir(),
                                 **{k: v for k, v in {"known": {}, "pace": 0}.items() if k in takes})
    logging.getLogger(errwatch.ARK).addHandler(hw)
    skland.bindings = lambda c: [
        {"appCode": "endfield", "bindingList": [{"uid": "1", "roles": [{"roleId": "1001", "serverId": "1"},
                                                                        {"roleId": "2002", "serverId": "2"}]}]},
        {"appCode": "arknights", "bindingList": [{"uid": "19237299"}]},
    ]
    resources._session["sk"] = None
    got = resources.skland_session(Tok)
    t0 = time.monotonic()
    while not grp.sent and time.monotonic() - t0 < 3:
        time.sleep(0.02)
    time.sleep(0.1)
    logging.getLogger(errwatch.ARK).removeHandler(hw)
    hw.close()
    check("没猜：会话里没有终末地角色", ("efRole" in got, got.get("uid")), (False, "19237299"))
    MULTI = getattr(texts, "SKLAND_MULTI_ROLE", "⚠️ 森空岛给了不止一个终末地角色，没有读")
    check("报群一条，标题是它自己的", [(t, a) for t, _, a in grp.sent], [(MULTI, True)])
    check("正文说几个、编号，没读", bool(grp.sent) and "森空岛这次给了 2 个终末地角色（角色编号 1001、2002）" in grp.sent[0][1], True)
    check("正文不说「服务器」", bool(grp.sent) and "服务器" in grp.sent[0][1], False)
    check("正文是人话", [texts.plain(b) for _, b, _ in grp.sent], [[]])
    check("拒绝是单独的一类（按类型认，不按字）", issubclass(getattr(skland, "SklandMultiRole", RuntimeError),
                                                    skland.SklandError), True)

    print("\n[今天：从账目数]")

    class St:
        def read_ledger(self, day):
            return [{"run_id": "a", "script": "MAA", "ok": True}, {"run_id": "b", "script": "OK-WW", "ok": False},
                    {"run_id": "c", "script": "MaaEnd", "ok": True}]

    check("跑了 3 失败 1 最近 MaaEnd", resources.today(St(), "2026-09-15"), {"跑了": 3, "失败": 1, "最近": "MaaEnd"})

    class StStop:
        """2026-09-30: the 停一切 press stopped MaaEnd (ok=False) - not a failure."""

        def read_ledger(self, day):
            return [{"run_id": "a", "script": "OK-WW", "ok": False, "raw": {"okww_error": "x"}},
                    {"run_id": "b", "script": "OK-WW", "ok": True, "raw": {"manual_stop": "09:46 停一切"}},
                    {"run_id": "c", "script": "MaaEnd", "ok": False, "raw": {"manual_stop": "09:46 停一切"}}]

    check("停一切停掉的不算失败（跑了 3 失败 1）", resources.today(StStop(), "2026-09-30"),
          {"跑了": 3, "失败": 1, "最近": "MaaEnd"})

    print("\n[today: failures by the daily headline's rule, on the machine's ledgers]")
    import json
    import shutil

    from _parts import tmpdir
    from ark_relay.core.ledger import State

    LEDGERS = fx_dir(Path(__file__), "fixtures") / "phone-ledgers"
    real_dir = tmpdir()
    for f in LEDGERS.glob("ledger-*.jsonl"):
        shutil.copy(f, real_dir / f.name)
    check("10-06: 5 runs, the update restart is not a failure",
          resources.today(State(real_dir), "2026-10-06"), {"跑了": 5, "失败": 0, "最近": "MAA"})
    check("10-07: 5 runs, the update restart is not a failure",
          resources.today(State(real_dir), "2026-10-07"), {"跑了": 5, "失败": 0, "最近": "MAA"})
    # A real failure on the same day is still counted.
    day06 = [json.loads(x) for x in (LEDGERS / "ledger-2026-10-06.jsonl").read_text(encoding="utf-8").splitlines()]
    bad = dict(day06[1], run_id="2026-10-06/wuwa/OK-WW-12-00-00", started="2026-10-06T12:00:00+08:00",
               ok=False, failed_tasks=["每日任务"])
    (real_dir / "ledger-2026-10-06.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in [*day06, bad]), encoding="utf-8")
    check("a real failure still counts", resources.today(State(real_dir), "2026-10-06")["失败"], 1)
    # The same failure inside a run-one.sh --test window is not the day's failure.
    (real_dir / "test-windows.json").write_text(json.dumps(
        [{"since": "2026-10-06T11:55:00+08:00", "until": "2026-10-06T12:30:00+08:00", "what": "OK-WW"}]),
        encoding="utf-8")
    check("a failure inside a test window does not count",
          resources.today(State(real_dir), "2026-10-06")["失败"], 0)

    print("\n[开机推送和停止前推送同时要会话：#10 不会读到做了一半的体力]")
    import threading

    calls["login"] = 0
    reads = {"n": 0}
    skland.bindings = lambda c: [
        {"appCode": "endfield", "bindingList": [{"uid": "1", "roles": [{"roleId": "1001", "serverId": "1"}]}]},
        {"appCode": "arknights", "bindingList": [{"uid": "19237299"}]},
    ]
    _REAL_CARD = getattr(skland, "endfield_card", None)

    def slow_card(cred, role, server):
        reads["n"] += 1
        time.sleep(0.3)
        return {"detail": {"dungeon": {"curStamina": 1, "maxStamina": 360, "maxTs": 2}}}

    skland.endfield_card = slow_card
    resources._session["sk"] = None
    seen = []

    def watch():
        t_end = time.monotonic() + 1.5
        while time.monotonic() < t_end:
            p = resources.probe()
            if p.get("at") and "dungeon" not in p and "错误" not in p:
                seen.append(p)
            time.sleep(0.005)

    w = threading.Thread(target=watch)
    w.start()
    ts = [threading.Thread(target=resources.skland_session, args=(Tok,)) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    w.join()
    check("没有哪一刻是「有时间、没体力也没原因」", seen[:1], [])
    check("读完 probe 里有体力", "dungeon" in resources.probe(), True)
    if _REAL_CARD is not None:
        skland.endfield_card = _REAL_CARD

    skland.get_did, skland.login, skland.refresh, skland.bindings = _REAL

    print("[today: the ledger cannot be read]")
    import logging

    class _Grab(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.n = 0

        def emit(self, record):
            self.n += 1

    class StBroken:
        def read_ledger(self, day):
            raise OSError("ledger locked")

    _g = _Grab()
    resources.log.addHandler(_g)
    getattr(resources, "_last_error", {}).clear()
    got = resources.today(StBroken(), "2026-10-10")
    check("unreadable -> no counts (no fake 0 failures), an error key", (got.get("失败"), "错误" in got), (None, True))
    check("unreadable -> one WARNING", _g.n, 1)
    resources.today(StBroken(), "2026-10-10")
    check("same condition again -> no second WARNING", _g.n, 1)
    resources.today(St(), "2026-09-15")
    resources.today(StBroken(), "2026-10-10")
    check("broken again after a good read -> WARNING again", _g.n, 2)
    resources.log.removeHandler(_g)


def _part_snapshot():
    import logging
    import sys
    from pathlib import Path

    from ark_relay.features import errwatch
    from ark_relay.features import snapshot

    class Grab(logging.Handler):
        def __init__(self):
            super().__init__()
            self.warned: list[str] = []

        def emit(self, record):
            if record.levelno >= logging.WARNING:
                self.warned.append(record.getMessage())

    grab = Grab()
    snapshot.log.addHandler(grab)
    snapshot.log.propagate = False

    calls: list[str] = []

    def fake(label):
        def f(out):
            calls.append(label)
            out[label] = "ok"
        return f

    saved = (snapshot._mas, snapshot._queues, snapshot._okww, snapshot._runtime,
             errwatch.relay_shutdown_issued, errwatch.os_shutdown)
    errwatch.os_shutdown = lambda: False

    snapshot._mas, snapshot._queues = fake("_mas"), fake("_queues")
    snapshot._okww, snapshot._runtime = fake("_okww"), fake("_runtime")

    errwatch.relay_shutdown_issued = lambda: False
    calls.clear()
    out = snapshot.read()
    check("没关机：四个都读", calls, ["_mas", "_queues", "_okww", "_runtime"])
    check("没关机：无 WARNING", grab.warned, [])

    errwatch.relay_shutdown_issued = lambda: True
    calls.clear()
    grab.warned.clear()
    out = snapshot.read()
    check("关机令已发：只读 _okww/_runtime，不碰 _mas/_queues", calls, ["_okww", "_runtime"])
    check("关机令已发：无 WARNING", grab.warned, [])
    check("_mas/_queues 不再写进结果", all(k not in out for k in ("_mas", "_queues")), True)
    check("_okww/_runtime 还在", ("_okww" in out, "_runtime" in out), (True, True))

    print("[10-10 04:28:47: Windows shutdown by hand, not the relay's own (SvcShutdown ran)]")
    errwatch.relay_shutdown_issued = lambda: False
    errwatch.os_shutdown = lambda: True
    calls.clear()
    grab.warned.clear()
    out = snapshot.read()
    check("手动关机：不碰 _mas/_queues", calls, ["_okww", "_runtime"])
    check("手动关机：无 WARNING", grab.warned, [])

    print("[a plain service stop (sc stop, the self-update restart): the machine stays up, so it is read]")
    errwatch.os_shutdown = lambda: False
    errwatch.mark_stopping()
    try:
        calls.clear()
        grab.warned.clear()
        out = snapshot.read()
        check("service stop only: all four read", calls, ["_mas", "_queues", "_okww", "_runtime"])
        snapshot._mas = lambda out: (_ for _ in ()).throw(ConnectionRefusedError("x"))
        grab.warned.clear()
        snapshot.read()
        check("service stop only: a section that fails still warns (pushed)", len(grab.warned), 1)
        snapshot._mas = fake("_mas")
    finally:
        errwatch.clear_stopping()

    print("[the shutdown begins while a section is being read]")
    state = {"down": False}
    errwatch.os_shutdown = lambda: state["down"]

    def gone(out):
        state["down"] = True
        raise ConnectionRefusedError("AUTO-MAS backend gone")

    snapshot._mas = gone
    grab.warned.clear()
    out = snapshot.read()
    check("读到一半开始关机：无 WARNING", grab.warned, [])
    check("读到一半开始关机：错误仍记进结果", "_MAS错误" in out, True)

    print("[not shutting down: a failing section still warns]")
    state["down"] = False

    def refused(out):
        raise ConnectionRefusedError("x")

    snapshot._mas = refused
    grab.warned.clear()
    out = snapshot.read()
    check("没关机时读不到：照样 WARNING", len(grab.warned), 1)

    print("[a phone publish reads only the runtime section (audit 11 #2)]")
    import types

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _parts import tmpdir
    from ark_relay.features import phone

    def runtime(out):
        calls.append("_runtime")
        out["ark-relay"], out["程序"] = "RUNNING", {"MAA": True}

    snapshot._runtime = runtime
    calls.clear()
    grab.warned.clear()
    pcfg = types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()), okww_dir=str(tmpdir()))
    st = phone.state_payload(pcfg, tmpdir())
    check("the publish calls only _runtime", calls, ["_runtime"])
    check("an AUTO-MAS that does not answer is not a WARNING from the publish", grab.warned, [])
    check("the phone still gets the runtime", st.get("run"), {"服务": "RUNNING", "在跑的": ["MAA"]})
    calls.clear()
    snapshot.read()
    check("config-check's full read still reads every section", calls, ["_queues", "_okww", "_runtime"])

    (snapshot._mas, snapshot._queues, snapshot._okww, snapshot._runtime,
     errwatch.relay_shutdown_issued, errwatch.os_shutdown) = saved
    snapshot.log.removeHandler(grab)

    print("[_queues: one queue's item list unreadable]")
    import urllib.error
    from unittest import mock

    item_err = {"exc": None}
    queue_info = {"q1": {"Info": {"Name": "早班", "TimeEnabled": True, "StartUpEnabled": False}}}

    def fake_post(path, body=None, timeout=15):
        if path == "/api/scripts/get":
            return {"data": {"s1": {"Info": {"Name": "MAA"}}}}
        if path == "/api/queue/get":
            return {"data": queue_info}
        if item_err["exc"] is not None:
            raise item_err["exc"]
        return {"data": {"i1": {"Info": {"ScriptId": "s1"}}}}

    class Grab2(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.warned = []

        def emit(self, record):
            if record.levelno >= logging.WARNING:
                self.warned.append(record)

    g2 = Grab2()
    snapshot.log.addHandler(g2)
    getattr(snapshot, "_last_error", {}).clear()
    with mock.patch.object(snapshot, "_post", fake_post), \
            mock.patch.object(errwatch, "relay_shutdown_issued", lambda: False), \
            mock.patch.object(errwatch, "os_shutdown", lambda: False):
        item_err["exc"] = urllib.error.HTTPError("u", 500, "boom", {}, None)
        out = {}
        snapshot._queues(out)
        q = out["队列"]["早班"]
        check("unreadable -> 脚本 stays [] (shape) and is marked", (q["脚本"], "脚本读不到" in q), ([], True))
        check("unreadable -> one WARNING", len(g2.warned), 1)
        snapshot._queues({})
        check("same condition again -> no second WARNING", len(g2.warned), 1)
        item_err["exc"] = None
        out = {}
        snapshot._queues(out)
        check("readable -> the list, no mark", (out["队列"]["早班"]["脚本"], "脚本读不到" in out["队列"]["早班"]),
              (["MAA"], False))
        item_err["exc"] = urllib.error.HTTPError("u", 500, "boom", {}, None)
        snapshot._queues({})
        check("broken again after a good read -> WARNING again", len(g2.warned), 2)
        item_err["exc"] = urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        raised = False
        try:
            snapshot._queues({})
        except Exception:  # noqa: BLE001
            raised = True
        check("backend gone (connection refused) -> the section fails as before", raised, True)
        # AUTO-MAS v5.7 replaced the bool StartUpEnabled with StartUpMode (Never / Always /
        # DailyFirst; app/models/config.py, tests/fixtures/automas-models/config.py.txt).
        item_err["exc"] = None
        got = {}
        for mode in ("Never", "Always", "DailyFirst"):
            queue_info["q1"]["Info"] = {"Name": "早班", "TimeEnabled": True, "StartUpMode": mode}
            out = {}
            snapshot._queues(out)
            got[mode] = out["队列"]["早班"]["开机跑"]
        check("v5.7 StartUpMode -> 开机跑", got, {"Never": False, "Always": True, "DailyFirst": True})
    snapshot.log.removeHandler(g2)

    print("\n[_mas: one script's user unreadable is marked, not dropped (audit 11 #5)]")

    def users_post(path, body=None, timeout=15):
        if path == "/api/scripts/get":
            return {"data": {"s1": {"Info": {"Name": "MAA"}}, "s2": {"Info": {"Name": "MaaEnd"}},
                             "s3": {"Info": {"Name": "OK-WW"}}}}
        if path == "/api/scripts/user/get" and body["scriptId"] == "s2":
            raise TimeoutError("timed out")
        if path == "/api/scripts/user/get" and body["scriptId"] == "s3":
            raise urllib.error.URLError("refused")
        return {"data": {"u1": {"Info": {"Stage": "1-7"}, "Task": {}}}}

    o = {}
    with mock.patch.object(snapshot, "_post", users_post):
        snapshot._mas(o)
    check("the readable script is there", (o.get("MAA") or {}).get("关卡"), "1-7")
    check("MaaEnd's section says its user could not be read", o.get("MaaEnd"), {"用户读不到": "TimeoutError: timed out"})
    check("OK-WW's too, under its usual key", sorted(o.get("OK-WW(MAS侧)") or {}), ["用户读不到"])

    print("\n[the phone page's relay state looks for the mutex the packaged main program holds]")
    import re
    _relay = Path(__file__).resolve().parents[1]
    _held = re.search(r'^MUTEX = "([^"]+)"', (_relay / "app_main.py").read_text(encoding="utf-8"), re.M)
    _watched = re.search(r'^MUTEX = "([^"]+)"',
                         (_relay.parent / "packaging" / "watchdog" / "ark_watchdog.py").read_text(encoding="utf-8"), re.M)
    check("snapshot, app_main and the watchdog name the same mutex",
          (snapshot._MAIN_LOCK_NAME, _held and _held.group(1).replace("\\\\", "\\"),
           _watched and _watched.group(1).replace("\\\\", "\\")),
          (snapshot._MAIN_LOCK_NAME,) * 3)

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))
    sys.exit(1 if fails else 0)


class _FakeInboxCos:
    prefix = "relay"
    host = "bucket.cos.ap-shanghai.myqcloud.com"

    def authorization(self, method, key):
        return f"sig {method} {key}"


def _verify_inbox_cos_doors(inbox, _lines, _real_once, _real_sleep, _real_cos_client):
    """验证 Inbox COS 命中即止（0 次 GitHub/jsDelivr 请求）与显式开关 ARK_INBOX_GITHUB_FALLBACK。"""
    import os

    _cos_answer: list = []
    _gh_answer: list = [None]
    _order: list = []

    def _fake_cos_once(cos, timeout=20, errors=None):
        _order.append("cos")
        got = _cos_answer[0] if _cos_answer else None
        if got is None and errors is not None:
            errors.append("cos: timed out")
        return got

    def _gh_once(url, timeout=20, errors=None):
        _order.append(inbox._netloc(url))
        return _gh_answer[0]

    saved_fb = os.environ.get(inbox.GITHUB_FALLBACK_ENV)
    inbox._log_inbox.addHandler(_lines)
    _real_cos_once = inbox._fetch_cos_once
    inbox._fetch_cos_once, inbox._fetch_once = _fake_cos_once, _gh_once
    inbox._cos_client = lambda: _FakeInboxCos()
    inbox.time.sleep = lambda s: None
    print("\n[COS door: COS 命中即止（0 次 GitHub/jsDelivr 请求），GitHub 4 门默认关闭须显式开关]")
    try:
        os.environ.pop(inbox.GITHUB_FALLBACK_ENV, None)
        _cos_answer[:], _gh_answer[:], _order[:] = [{"version": 12, "commands": []}], [{"version": 11, "commands": []}], []
        _lines.got.clear()
        check("COS 命中有效 JSON 立即返回", (inbox._fetch(inbox.DEFAULT_URL) or {}).get("version"), 12)
        check("COS 命中时 0 次请求 GitHub/jsDelivr", _order, ["cos"])
        _cos_answer[:], _gh_answer[:], _order[:] = [], [{"version": 11, "commands": []}], []
        _lines.got.clear()
        check("默认开关关闭且 COS 失败：直接返回 None 不回退 GitHub", inbox._fetch(inbox.DEFAULT_URL), None)
        check("默认开关关闭且 COS 失败：0 次请求 GitHub/jsDelivr", all(x == "cos" for x in _order), True)
        check("the WARNING names the COS door too", any("cos: timed out" in m for m in _lines.got), True)
        os.environ[inbox.GITHUB_FALLBACK_ENV] = "1"
        _cos_answer[:], _gh_answer[:], _order[:] = [{"version": 10, "commands": []}], [{"version": 11, "commands": []}], []
        check("开启备用开关但 COS 已命中：仍以 COS 立即返回", (inbox._fetch(inbox.DEFAULT_URL) or {}).get("version"), 10)
        check("开启备用开关但 COS 已命中：仍 0 次请求 GitHub/jsDelivr", _order, ["cos"])
        _cos_answer[:], _order[:] = [], []
        _lines.got.clear()
        check("开启备用开关且 COS 挂了：GitHub 备用门兜底交付", (inbox._fetch(inbox.DEFAULT_URL) or {}).get("version"), 11)
        check("COS down while fallback door answered: nothing said", _lines.got, [])
        _gh_answer[:] = [None]
        _lines.got.clear()
        check("COS and every GitHub door down: None", inbox._fetch(inbox.DEFAULT_URL), None)
        inbox._cos_client = lambda: None
        _gh_answer[:], _order[:] = [{"version": 11, "commands": []}], []
        inbox._fetch(inbox.DEFAULT_URL)
        check("COS not configured on the machine (fallback on): COS not asked", "cos" in _order, False)
    finally:
        inbox._fetch_cos_once, inbox._fetch_once = _real_cos_once, _real_once
        inbox._cos_client, inbox.time.sleep = _real_cos_client, _real_sleep
        inbox._log_inbox.removeHandler(_lines)
        if saved_fb is None:
            os.environ.pop(inbox.GITHUB_FALLBACK_ENV, None)
        else:
            os.environ[inbox.GITHUB_FALLBACK_ENV] = saved_fb


def _part_inbox_poll():
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from ark_relay.features import phone as inbox
    from _parts import tmpdir

    class FakeInbox(inbox.Inbox):
        """不联网：把「取回来的那份 JSON」直接塞进来。"""

        payload = None

        def _fetch_or_none(self):
            return self.payload

    def box(payload):
        b = FakeInbox(tmpdir())
        b.payload = payload
        return b

    print("[版本号严格变大才执行]")
    b = box({"version": 5, "name": "第一批", "commands": []})
    ver, msgs = b.poll()
    check("第一次收到就执行", ver, 5)
    check("推送里带了名字", "第一批" in msgs[0], True)

    b.payload = {"version": 5, "name": "同一版", "commands": []}
    ver, msgs = b.poll()
    check("同一个版本号不重放", msgs, [])
    check("版本号没退回去", ver, 5)

    b.payload = {"version": 4, "name": "更旧的（CDN 发的旧副本）", "commands": []}
    ver, msgs = b.poll()
    check("更旧的版本不执行", msgs, [])
    check("版本号还是 5", ver, 5)

    b.payload = {"version": 6, "name": "第二批", "commands": []}
    ver, msgs = b.poll()
    check("更新的版本才执行", ver, 6)

    print("\n[取不到 ≠ 没有新东西：调用方要能分辨]")
    b = box({"version": 9, "commands": []})
    b.poll()
    check("取到了", b.last_fetch_ok, True)
    b.payload = None
    ver, msgs = b.poll()
    check("取不到时说取不到", b.last_fetch_ok, False)
    check("取不到时不动版本号", ver, 9)
    check("取不到时不推送", msgs, [])

    print("\n[文件本身不成形要拒绝，而且不能记账]")
    b = box({"version": "不是整数", "commands": []})
    ver, msgs = b.poll()
    check("版本号不是整数 → 忽略", (ver, msgs), (0, []))
    b.payload = {"version": 3, "commands": "不是数组"}
    ver, msgs = b.poll()
    check("commands 不是数组 → 忽略", (ver, msgs), (0, []))
    check("忽略之后版本号仍是 0（没记账）", b.applied_version, 0)

    print("\n[应用中途炸了：要说清楚，而且必须记账，不许下次开机整批重放]")
    b = box({"version": 11, "name": "会炸的一批", "commands": [{"action": "queue"}]})
    b._apply = lambda cmds: (_ for _ in ()).throw(OSError("盘满了"))
    ver, msgs = b.poll()
    check("版本号照样记下", b.applied_version, 11)
    check("说了是中途出错", any("应用中途出错" in m for m in msgs), True)
    check("说了这批指令不会再执行一遍", any("不会再执行一遍" in m for m in msgs), True)

    print("\n[记账落在 state.json 里，换一个实例也读得到]")
    d = tmpdir()
    b1 = FakeInbox(d)
    b1.payload = {"version": 21, "commands": []}
    b1.poll()
    b2 = FakeInbox(d)
    check("另一个实例读到同一个版本号", b2.applied_version, 21)
    saved = json.loads((d / "state.json").read_text(encoding="utf-8"))
    check("存在 queues/inbox_version 里", saved["queues"]["inbox_version"], "21")

    print("\n[用户写的 note 要原样出现在推送正文里]")
    b = box({"version": 31, "name": "改基质地点", "note": "换成清波寨，VFTheHub 刷不出来",
             "commands": []})
    _, msgs = b.poll()
    body = "\n".join(msgs)
    check("note 在正文里", "换成清波寨" in body, True)
    check("名字在标题里", "改基质地点" in msgs[0], True)

    print("\n[没有 automas 路径时，明说跳过而不是假装做了]")
    b = box({"version": 41, "commands": [
        {"action": "queue", "name": "早班", "enabled": True},
        {"action": "sanity_plan", "tab": "x"},
    ]})
    _, msgs = b.poll()
    body = "\n".join(msgs)
    check("队列那条说了跳过", "✗ 队列：找不到 AUTO-MAS 目录" in body, True)
    check("理智方案那条说了跳过", "✗ 理智方案：找不到 AUTO-MAS 目录" in body, True)

    print("\n[maaend_option is gone (audit 11 #8): refused, nothing written]")
    d = tmpdir()
    mfile = d / "automas" / "data" / "sid1" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
    mfile.parent.mkdir(parents=True)
    mfile.write_text(json.dumps({"instances": [{"tasks": [{"taskName": "T", "optionValues": {
        "O": {"type": "switch", "value": False}}}]}]}), encoding="utf-8")
    before = mfile.read_text(encoding="utf-8")
    b = FakeInbox(d / "state", automas_dir=d / "automas")
    b.payload = {"version": 43, "commands": [
        {"action": "maaend_option", "task": "T", "option": "O", "value": "false"}]}
    _, msgs = b.poll()
    check("refused by the whitelist", any(m.startswith("✗ maaend_option") for m in msgs), True)
    check("the master copy is untouched", mfile.read_text(encoding="utf-8"), before)
    check("the writer module is gone", (Path(inbox.__file__).parent / "maaend.py").exists(), False)

    _calls = []
    def _fake_fetch(url, *a, **k):
        _calls.append(url)
        return None if "todo.json" in url else {"version": 5, "commands": [], "name": "x"}
    _real_fetch = inbox._fetch
    inbox._fetch = _fake_fetch
    try:
        _ib = inbox.Inbox(tmpdir(), "https://raw.githubusercontent.com/herclyon1/maa/main/inbox/todo.json")
        _got = _ib._fetch_or_none()
        check("过期地址取不到时退回内置地址", _got is not None and _got.get("version"), 5)
        check("先试了配置的，再试内置的", [("todo.json" in u) for u in _calls], [True, False])
        check("之后直接用内置地址", _ib.url, inbox.DEFAULT_URL)
        _calls.clear()
        _ib2 = inbox.Inbox(tmpdir(), inbox.DEFAULT_URL)
        _ib2._fetch_or_none()
        check("本来就是内置地址时不重复试", len(_calls), 1)
    finally:
        inbox._fetch = _real_fetch

    import logging

    class _Lines(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.got = []
            self.infos = []

        def emit(self, record):
            if record.levelno >= logging.WARNING:
                self.got.append(record.getMessage())
            elif record.levelno == logging.INFO:
                self.infos.append(record.getMessage())

    _lines = _Lines()
    inbox._log_inbox.addHandler(_lines)
    old_inbox_lvl = inbox._log_inbox.level
    inbox._log_inbox.setLevel(logging.DEBUG)
    _real_once, _real_sleep = inbox._fetch_once, inbox.time.sleep
    inbox.time.sleep = lambda s: None
    _answers: list = []

    def _fake_once(url, timeout=20, errors=None):
        got = _answers.pop(0) if _answers else None
        if got is None and errors is not None:
            errors.append(f"{inbox._netloc(url)}: timed out")
        return got

    import os

    def _restore_env(name: str, saved_val) -> None:
        if saved_val is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = saved_val

    print("\n[a round with no door answering, then a later round got it: transient retry at INFO]")
    inbox._fetch_once = _fake_once
    _real_cos_client = inbox._cos_client
    inbox._cos_client = lambda: None     # GitHub doors only in this section (with explicit opt-in switch)
    _saved_gh_fb = os.environ.get(inbox.GITHUB_FALLBACK_ENV)
    os.environ[inbox.GITHUB_FALLBACK_ENV] = "1"
    try:
        doors = len(inbox._alternates(inbox.DEFAULT_URL))
        _answers[:] = [None] * doors + [{"version": 7, "commands": []}] + [None] * (doors - 1)
        _lines.got.clear()
        _lines.infos.clear()
        got = inbox._fetch(inbox.DEFAULT_URL)
        check("round 1 no door, round 2 got it", (got or {}).get("version"), 7)
        check("no WARNING for transient retry; recorded at INFO", _lines.got, [])
        check("it says which round got it, plain first line",
              [m.splitlines()[0] for m in _lines.infos if "待办文件前" in m], ["待办文件前 1 轮一扇门都没取到，第 2 轮取到了"])
        _answers[:] = []
        _lines.got.clear()
        check("every round fails: None", inbox._fetch(inbox.DEFAULT_URL), None)
        check("a plain WARNING (pushed)",
              [("一扇门都没取到（试了" in m) for m in _lines.got], [True])
        _answers[:] = [{"version": 8, "commands": []}] + [None] * (doors - 1)
        _lines.got.clear()
        inbox._fetch(inbox.DEFAULT_URL)
        check("first round got it (other doors failing is not a fault): nothing said", _lines.got, [])
    finally:
        inbox._fetch_once, inbox.time.sleep = _real_once, _real_sleep
        inbox._cos_client = _real_cos_client
        inbox._log_inbox.removeHandler(_lines)
        inbox._log_inbox.setLevel(old_inbox_lvl)
        _restore_env(inbox.GITHUB_FALLBACK_ENV, _saved_gh_fb)

    _verify_inbox_cos_doors(inbox, _lines, _real_once, _real_sleep, _real_cos_client)

    print("\n[COS not configured (no COS_* in the environment): no COS door]")

    _saved = {k: os.environ.pop(k) for k in ("COS_SECRET_ID", "COS_SECRET_KEY", "COS_BUCKET", "COS_REGION")
              if k in os.environ}
    try:
        check("no client", inbox._cos_client(), None)
    finally:
        os.environ.update(_saved)

    print("\n[the COS door's own request: signed GET of relay/queue/config.json]")
    import io
    import urllib.error

    _seen: list = []

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _urlopen_ok(req, timeout=None):
        _seen.append((req.full_url, req.get_header("Authorization")))
        return _Resp(json.dumps({"version": 2026100701, "commands": []}).encode())

    def _urlopen_404(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    _real_urlopen = inbox.urllib.request.urlopen
    try:
        inbox.urllib.request.urlopen = _urlopen_ok
        got = inbox._fetch_cos_once(_FakeInboxCos())
        check("reads the version", (got or {}).get("version"), 2026100701)
        check("object key under relay/ (kept by the lifecycle rule)",
              _seen[0][0], "https://bucket.cos.ap-shanghai.myqcloud.com/relay/queue/config.json")
        check("signed for that key", _seen[0][1], "sig GET relay/queue/config.json")
        inbox.urllib.request.urlopen = _urlopen_404
        errs: list = []
        _lines.got.clear()
        inbox._log_inbox.addHandler(_lines)
        check("no object yet: None", inbox._fetch_cos_once(_FakeInboxCos(), errors=errs), None)
        check("noted for the all-doors warning", len(errs) == 1 and errs[0].startswith("cos:"), True)
        check("one door failing logs nothing above debug", _lines.got, [])
    finally:
        inbox.urllib.request.urlopen = _real_urlopen
        inbox._log_inbox.removeHandler(_lines)

    print("\n[the receipt of an order.sh batch: all through -> log only; any ✗ -> the group, with the ✗ lines]")
    import types as _types

    class _Stub(_types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return lambda *a, **k: None

    for _name in ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                  "servicemanager", "win32process", "pythoncom"):
        sys.modules.setdefault(_name, _Stub(_name))
    import logging

    import boot_stages
    from ark_relay.core import texts
    from ark_relay.core.notify import route_of

    class _Note:
        def __init__(self):
            self.sent = []

        def send(self, title, body="", alert=False, **_k):
            self.sent.append((title, body, alert))
            return []

    def collected(payload, lines):
        """One collect('boot') over a batch whose commands answer `lines` (None: _apply raises)."""
        b = box(payload)
        if lines is None:
            b._apply = lambda cmds: (_ for _ in ()).throw(OSError("盘满了"))
        else:
            b._apply = lambda cmds: list(lines)
        n = _Note()
        engine = _types.SimpleNamespace(scripts_running=lambda: False)
        boot_stages._make_collect(b, engine, n, logging.getLogger("ark.test_phone"), [False])("boot")
        check("one send", len(n.sent), 1)
        return n.sent[0] if n.sent else ("", "", False)

    DEBUG_OK = ("✅ 🔧 调试模式已开启，至 10-12 21:10（下次预定开机 10-12 21:20 前 10 分钟）：不关机。"
            "注意：要让机器什么都不刷，还需停用相应队列。")
    title, body, alert = collected({"version": 2026101201, "name": "调试模式", "note": "从电脑发来的指令：调试模式",
                                    "commands": [{"action": "debug_mode"}]}, [DEBUG_OK])
    check("all through: the title is the receipt", title, "⚙️ 配置已更新：调试模式")
    check("all through: log only, not his Server酱", route_of(title, alert=alert), "log")
    title, body, alert = collected({"version": 2026101202, "name": "空（安全状态）", "commands": []}, [])
    check("an empty batch: log only", route_of(title, alert=alert), "log")
    FAILED = "✗ set_stage: 「YW-4」MAA 走不到，修改失败"
    title, body, alert = collected({"version": 2026101203, "name": "改关卡", "commands": [{}, {}]}, [DEBUG_OK, FAILED])
    check("a ✗ line: the phone's failure title, with the batch name", title, f"{texts.CONFIG_FAILED}：改关卡")
    check("a ✗ line: the group", route_of(title, alert=alert), "group")
    check("the push carries the failed line", FAILED in body, True)
    title, body, alert = collected({"version": 2026101204, "name": "会炸的一批", "commands": [{}]}, None)
    check("broken mid-batch: the group", route_of(title, alert=alert), "group")
    check("broken mid-batch: says so", "应用中途出错" in body, True)
    check("the receipt title is log only even with alert=True, so a failure must not use it",
          route_of("⚙️ 配置已更新：x", alert=True), "log")


def _part_monthcard_concurrency_and_io():
    """monthcard.json: locked RMW, transient lock retries, persistent OSError never wipes entries."""
    import json
    import threading
    from datetime import date
    from unittest import mock

    from ark_relay.core import statestore, texts
    from ark_relay.features import phone

    D = date(2026, 9, 26)
    sd = tmpdir()
    for game, left in (("明日方舟", 3), ("终末地", 4), ("鸣潮", 2)):
        ok, _ = phone.apply(sd, {"game": game, "left": left}, today=D)
        check(f"初始登记 {game}", ok, True)
    before_bytes = (sd / phone.FILE).read_bytes()

    print("[瞬时 PermissionError：重试后读到原文件，三家月卡一个不少]")
    real_read_bytes = Path.read_bytes
    attempts = {"n": 0}

    def flaky_read(self):
        if self.name == phone.FILE and attempts["n"] < 2:
            attempts["n"] += 1
            raise PermissionError(13, "locked")
        return real_read_bytes(self)

    with mock.patch.object(statestore, "LOCK_WAITS", (0.001, 0.001, 0.001)), \
            mock.patch.object(Path, "read_bytes", flaky_read):
        ok, msg = phone.apply(sd, {"game": "鸣潮", "left": 5}, today=D)
    check("重试后登记成功", (ok, attempts["n"]), (True, 2))
    st = phone.status(sd, today=D)
    check("三家月卡都在", sorted(st), sorted(["明日方舟", "终末地", "鸣潮"]))
    check("鸣潮已更新", st["鸣潮"]["还剩"], 5)

    print("\n[持续 OSError：不写 .bad、不清空原文件，apply 失败、mark_sent 放弃写回]")
    saved_bytes = (sd / phone.FILE).read_bytes()

    def locked_read(self):
        if self.name == phone.FILE:
            raise PermissionError(13, "still locked")
        return real_read_bytes(self)

    with mock.patch.object(statestore, "LOCK_WAITS", (0.001,)), \
            mock.patch.object(Path, "read_bytes", locked_read):
        ok_a, msg_a = phone.apply(sd, {"game": "鸣潮", "left": 10}, today=D)
        phone.mark_sent(sd, today=D)
        st_ro = phone.status(sd, today=D)
        dn_ro = phone.due_notice(sd, today=D)
    check("apply 明确失败且文案通白话", (ok_a, texts.plain(msg_a)), (False, []))
    check("读接口不抛", (st_ro, dn_ro), ({}, None))
    check("没有生成 .bad", (sd / (phone.FILE + ".bad")).exists(), False)
    check("原文件一字节没动（三家月卡未清空）", (sd / phone.FILE).read_bytes(), saved_bytes)
    check("恢复可读后三家都在", sorted(phone.status(sd, today=D)), sorted(["明日方舟", "终末地", "鸣潮"]))

    print("\n[坏 JSON 仍照旧另存 .bad 并恢复]")
    bad_dir = tmpdir()
    (bad_dir / phone.FILE).write_bytes(before_bytes[:5])
    check("坏 JSON 读成空", phone.status(bad_dir, today=D), {})
    check("生成 .bad 备份", (bad_dir / (phone.FILE + ".bad")).read_bytes(), before_bytes[:5])

    print("\n[并发 apply / due_notice / mark_sent：三家月卡和已提醒标记不互相覆盖]")
    cd = tmpdir()
    phone.apply(cd, {"game": "明日方舟", "left": 2}, today=D)
    phone.apply(cd, {"game": "终末地", "left": 3}, today=D)
    phone.apply(cd, {"game": "鸣潮", "left": 4}, today=D)
    errs: list[Exception] = []
    barrier = threading.Barrier(4)

    def worker(fn):
        try:
            barrier.wait(5)
            for i in range(15):
                fn(i)
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    threads = [
        threading.Thread(target=worker, args=(lambda i: phone.apply(cd, {"game": "明日方舟", "left": 2 + (i % 3)}, today=D),)),
        threading.Thread(target=worker, args=(lambda i: phone.apply(cd, {"game": "终末地", "left": 3 + (i % 3)}, today=D),)),
        threading.Thread(target=worker, args=(lambda i: phone.apply(cd, {"game": "鸣潮", "left": 4 + (i % 3)}, today=D),)),
        threading.Thread(target=worker, args=(lambda i: (phone.due_notice(cd, today=D), phone.mark_sent(cd, today=D)),)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    check("并发无异常", errs, [])
    final_raw = json.loads((cd / phone.FILE).read_text(encoding="utf-8"))
    check("三家月卡和 _notified 全部保住",
          (sorted(g for g in final_raw if g in phone.DAYS), final_raw.get("_notified")),
          (sorted(["明日方舟", "终末地", "鸣潮"]), D.isoformat()))

    print("\n[CmdQueue 持续 OSError：add 抛错而不清空排队文件]")
    qd = tmpdir()
    q = phone.CmdQueue(qd)
    q.add({"action": "set_config", "value": "1-7", "_meta": {"ntfy_id": "keep-1"}})
    q_before = q.path.read_bytes()
    real_read_text = Path.read_text

    def locked_q_read(self, *a, **k):
        if self.name == phone.CMD_QUEUE_FILE:
            raise PermissionError(13, "queue locked")
        return real_read_text(self, *a, **k)

    with mock.patch.object(statestore, "LOCK_WAITS", (0.001,)), \
            mock.patch.object(Path, "read_text", locked_q_read):
        check("持续锁死时 add 拒绝写回",
              _raises(lambda: q.add({"action": "set_config", "value": "TO-5", "_meta": {"ntfy_id": "new-2"}})),
              True)
    check("原排队文件未被清空", q.path.read_bytes(), q_before)


def _part_state_pusher_concurrency():
    """StatePusher, Mailbox.publish, send_state and publish_state stay serialized across threads."""
    import logging
    import threading
    import time
    import types

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                "win32con", "win32file", "servicemanager", "win32process",
                "win32security", "win32ts", "win32profile", "wmi", "pythoncom",
                "win32com", "win32com.client")

    import boot_stages
    from ark_relay.features import machinecheck as mc
    from ark_relay.features import phone

    print("[StatePusher 并发 __call__ 串行执行 _publish，且不阻塞 answered / 停止前]")
    active = {"n": 0, "max": 0}
    seen_whys: list[str] = []
    started_first = threading.Event()
    release_first = threading.Event()

    def slow_publish(why: str) -> bool:
        active["n"] += 1
        active["max"] = max(active["max"], active["n"])
        try:
            seen_whys.append(why)
            if why == "first":
                started_first.set()
                release_first.wait(5)
            else:
                time.sleep(0.02)
            return True
        finally:
            active["n"] -= 1

    pusher = phone.StatePusher(slow_publish)
    t1 = threading.Thread(target=pusher, args=("first",))
    t2 = threading.Thread(target=pusher, args=("second",))
    t1.start()
    check("first 已进入 _publish", started_first.wait(5), True)
    t2.start()
    time.sleep(0.05)
    check("answered 在 _publish 期间不死锁", pusher.answered(time.time()), False)
    check("second 在锁外等待，并发数为 1", active["max"], 1)
    release_first.set()
    t1.join(5)
    t2.join(5)
    check("两条都发完且从未重叠", (active["max"], seen_whys), (1, ["first", "second"]))

    print("\n[send_state + Mailbox.publish 并发：不串写 last_error / last_route]")
    sd = tmpdir()
    mb = phone.Mailbox("topic-lock", "8964", sd)
    mb.RETRY_AFTER = 0
    post_entered = threading.Event()
    post_release = threading.Event()
    post_count = {"n": 0}

    def fake_post(data: bytes, kind: str) -> bool:
        post_count["n"] += 1
        idx = post_count["n"]
        if idx == 1:
            mb.last_error = "第一路超时（试了 2 次）"
            post_entered.set()
            post_release.wait(5)
            return False
        mb.last_error = ""
        return True

    mb._post = fake_post
    cfg = types.SimpleNamespace(state_dir=sd, automas_dir=str(tmpdir()),
                                maaend_dir=str(tmpdir()), okww_dir=str(tmpdir()))
    res_a: list = []
    res_b: list = []
    saved_payload = phone.state_payload
    phone.state_payload = lambda c, d: {"at": 1}
    try:
        ta = threading.Thread(target=lambda: res_a.append(phone.send_state(mb, cfg, "第一路")))
        tb = threading.Thread(target=lambda: res_b.append(phone.send_state(mb, cfg, "第二路")))
        ta.start()
        check("第一路已进入 publish", post_entered.wait(5), True)
        tb.start()
        time.sleep(0.05)
        post_release.set()
        ta.join(5)
        tb.join(5)
    finally:
        phone.state_payload = saved_payload
    check("第一路拿到自己的真实失败原因，没被第二路清成空",
          (res_a[0][0], res_a[0][2]), (False, "第一路超时（试了 2 次）"))
    check("第二路成功", res_b[0][0], True)

    print("\n[_start_phone_channel 并发 publish_state：tally 计数与 #39 始终一致]")

    class SlowBox:
        def __init__(self, topic, pin, state_dir, cos=None):
            self.topic, self.cos, self.enabled = topic, cos, True
            self.quota = phone.Quota(state_dir)
            self.last_error, self.last_route = "", ""
            self._n = 0

        def publish(self, body):
            self._n += 1
            if self._n == 2:
                time.sleep(0.03)
                self.last_route = ""
                self.last_error = "ntfy 回 502（试了 2 次）"
                return False
            time.sleep(0.02)
            self.last_error = ""
            self.last_route = "腾讯云"
            return True

        def report(self):
            return {"connected": True, "down_since": None, "drops": [], "backlog_missed": False,
                    "backlog_why": "", "backlog_late": None}

        def fetch(self):
            return []

        def listen(self, on_cmd, stop, **kw):
            return None

    class QuietHb:
        def __init__(self, *a, **k):
            pass

        def loop(self, stop):
            return None

        def cos_report(self):
            return {"cos": False}

    saved = (phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas)
    phone.Mailbox, phone.Heartbeat = SlowBox, QuietHb
    phone.state_payload = lambda c, d: {"at": 1}
    boot_stages.ensure_automas = lambda *a, **k: True
    lg = logging.getLogger("ark.test_phone")
    prev_prop = lg.propagate
    null_h = logging.NullHandler()
    lg.addHandler(null_h)
    lg.propagate = False
    try:
        sd2 = tmpdir()
        cfg2 = types.SimpleNamespace(phone_topic="t-conc", phone_pin="8964", state_dir=sd2,
                                     cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="")
        svc = types.SimpleNamespace(stop_event=None)
        eng = types.SimpleNamespace(scripts_running=lambda: False)
        notifier = types.SimpleNamespace(send=lambda *a, **k: [])
        push = phone._start_phone_channel(svc, cfg2, eng, notifier, lg)  # 开机 = 1st (ok)
        # 3 concurrent publishes (2nd fails, 3rd/4th succeed), then 关机前 (5th ok)
        workers = [threading.Thread(target=push, args=(f"并发{i}",)) for i in range(3)]
        for t in workers:
            t.start()
        for t in workers:
            t.join(5)
        push("关机前")
        row = mc.read(sd2).get("#39") or {}
        ev = str(row.get("evidence") or "")
        check("#39 记录精确：上报 5 次、送到 4 次、失败 1 次带真实原因",
              ("上报状态 5 次，送到 4 次（腾讯云 4）" in ev, "1 份没送到" in ev, "ntfy 回 502" in ev),
              (True, True, True))
    finally:
        lg.propagate = prev_prop
        lg.removeHandler(null_h)
        phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas = saved


def _part_stage_paths_v57_and_estop_kill():
    """commands._STAGE_PATHS covers AUTO-MAS v5.7+ Stage.*; redbutton._estop_kill bounds taskkill."""
    import os
    from unittest import mock

    from ark_relay.core import config as _config
    from ark_relay.features import commands, preupdate, redbutton, okww_overlay

    print("[commands._STAGE_PATHS 包含 v5.7+ 的 Stage.Stage / Stage.Stage_1..3]")
    for p in ("Info.Stage", "Info.Stage_1", "Info.Stage_2", "Info.Stage_3",
              "Stage.Stage", "Stage.Stage_1", "Stage.Stage_2", "Stage.Stage_3"):
        check(f"{p} 在 _STAGE_PATHS 里", p in commands._STAGE_PATHS, True)

    api_calls: list = []
    orig_refusal = commands._stage_refusal
    orig_api = commands._user_item_via_api
    orig_automas = os.environ.get("ARK_AUTOMAS_DIR")
    os.environ["ARK_AUTOMAS_DIR"] = str(tmpdir())
    commands._stage_refusal = lambda s: (f"「{s}」MAA 走不到，修改失败" if s == "YW-4" else "")
    commands._user_item_via_api = lambda s, p, v: (api_calls.append((s, p, v)), ("", "1-7", v))[1]
    try:
        for p in ("Stage.Stage", "Stage.Stage_1", "Stage.Stage_2", "Stage.Stage_3"):
            api_calls.clear()
            ok, msg = commands._set_config({"script": "MAA", "path": p, "value": "YW-4"})
            check(f"{p} 写不可达关卡被闸门拦下", (ok, "MAA 走不到" in msg, api_calls), (False, True, []))
        api_calls.clear()
        ok_ok, _ = commands._set_config({"script": "MAA", "path": "Stage.Stage", "value": "1-7"})
        check("Stage.Stage 写可达关卡放行", (ok_ok, api_calls), (True, [("MAA", "Stage.Stage", "1-7")]))
        api_calls.clear()
        ok_dash, _ = commands._set_config({"script": "MAA", "path": "Stage.Stage_1", "value": "-"})
        check("Stage.Stage_1 写 '-' 放行", (ok_dash, api_calls), (True, [("MAA", "Stage.Stage_1", "-")]))
        api_calls.clear()
        ok_star, _ = commands._set_config({"script": "MAA", "path": "Stage.Stage", "value": "*"})
        check("Stage.Stage 写 '*' 放行", (ok_star, api_calls), (True, [("MAA", "Stage.Stage", "*")]))
        api_calls.clear()
        ok_other, _ = commands._set_config({"script": "MaaEnd", "path": "Stage.Stage", "value": "YW-4"})
        check("非 MAA 脚本不拦", (ok_other, api_calls), (True, [("MaaEnd", "Stage.Stage", "YW-4")]))
    finally:
        commands._stage_refusal = orig_refusal
        commands._user_item_via_api = orig_api
        if orig_automas is None:
            os.environ.pop("ARK_AUTOMAS_DIR", None)
        else:
            os.environ["ARK_AUTOMAS_DIR"] = orig_automas

    check("理智药拒绝布尔和浮点",
          (commands._set_medicine(True)[0], commands._set_medicine(3.5)[0]), (False, False))
    check("等待秒数拒绝布尔和浮点",
          (commands._set_wait_time(True)[0], commands._set_wait_time(60.5)[0]), (False, False))

    print("\n[redbutton._estop_kill 走 winproc(tree=True, timeout>0) 且单进程失败/异常不阻断其余与 _okww_quiesce]")
    from ark_relay.core import winproc
    seen_kills: list[tuple[str, bool, float]] = []
    quiesced: list[int] = []

    def fake_term(names, *, tree=False, timeout=10.0):
        target = list(names)[0]
        seen_kills.append((target, tree, timeout))
        if target == "MAA.exe":
            return False, "等待超时"
        if target == "Endfield.exe":
            raise OSError("access denied")
        return True, ""

    with mock.patch.object(winproc, "terminate_by_name", fake_term), \
            mock.patch.object(preupdate, "_okww_quiesce", lambda: quiesced.append(1)):
        redbutton._estop_kill()

    check("每个目标程序都跑了 terminate_by_name", [c[0] for c in seen_kills], list(redbutton._ESTOP_EXES))
    check("每次都带 tree=True 且正数 timeout",
          all(tree is True and isinstance(t, (int, float)) and t > 0 for _, tree, t in seen_kills), True)
    check("前面失败/OSError 后仍执行了 _okww_quiesce", quiesced, [1])

    print("\n[redbutton._estop_alive UNKNOWN 不误报清空，完整名精确匹配防子串误判]")
    with mock.patch.object(_config, "IS_WINDOWS", True), \
            mock.patch.object(okww_overlay, "okww_running", lambda: False):
        with mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.UNKNOWN, [])):
            check("进程表 UNKNOWN 按读不到处理", redbutton._estop_alive(), ["读不到正在运行的程序列表"])
        snap_rows = [
            winproc.ProcInfo(pid=10, name="EpicGames.exe", exe="", cmdline=(), create_time=1.0),
            winproc.ProcInfo(pid=20, name="client-win64-shipping.exe", exe="", cmdline=(), create_time=1.0),
        ]
        with mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.ALIVE, snap_rows)):
            check("EpicGames.exe 不误判为 Games.exe，大小写无关匹配鸣潮",
                  redbutton._estop_alive(), ["Client-Win64-Shipping.exe"])


def _part_snapshot_runtime_csv():
    """snapshot._runtime 走 winproc.any_running，大小写不敏感、完整进程名不截断、UNKNOWN 不伪造全 False。"""
    from unittest import mock

    from ark_relay.core import winproc
    from ark_relay.features import redbutton, snapshot

    print("[snapshot._runtime 走 winproc，大小写不敏感、不截断长进程名、不误判子串]")
    snap_rows = [
        winproc.ProcInfo(pid=100, name="auto-mas.exe", exe="", cmdline=(), create_time=1.0),
        winproc.ProcInfo(pid=200, name="client-win64-shipping.exe", exe="", cmdline=(), create_time=1.0),
        winproc.ProcInfo(pid=201, name="WUTHERING WAVES.EXE", exe="", cmdline=(), create_time=1.0),
        winproc.ProcInfo(pid=300, name="FakeMAA.exe", exe="", cmdline=(), create_time=1.0),
    ]

    saved_cache = dict(snapshot._okww_alive)
    try:
        snapshot._okww_alive.update(at=None, alive=None)
        with mock.patch.object(snapshot, "_relay_state", lambda: "RUNNING"), \
                mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.ALIVE, snap_rows)), \
                mock.patch.object(redbutton, "_okww_python_alive", lambda: False):
            out: dict = {}
            snapshot._runtime(out)
        progs = out.get("程序") or {}
        check("小写 AUTO-MAS / 25 字符鸣潮 / 大写启动器全部命中",
              (progs.get("AUTO-MAS"), progs.get("Client-Win64-Shipping"), progs.get("Wuthering Waves")),
              (True, True, True))
        check("FakeMAA.exe 不误判成 MAA", progs.get("MAA"), False)

        print("\n[多进程与 UNKNOWN 失败场景]")
        snapshot._okww_alive.update(at=None, alive=None)
        rows2 = [
            winproc.ProcInfo(pid=1, name="auto-mas.exe", exe="", cmdline=(), create_time=1.0),
            winproc.ProcInfo(pid=2, name="maa.exe", exe="", cmdline=(), create_time=1.0),
        ]
        with mock.patch.object(snapshot, "_relay_state", lambda: "RUNNING"), \
                mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.ALIVE, rows2)), \
                mock.patch.object(redbutton, "_okww_python_alive", lambda: False):
            out2: dict = {}
            snapshot._runtime(out2)
        check("小写进程名照样识别",
              (out2["程序"]["AUTO-MAS"], out2["程序"]["MAA"]), (True, True))

        snapshot._okww_alive.update(at=None, alive=None)
        rows3 = [winproc.ProcInfo(pid=5, name="Endfield.exe", exe="", cmdline=(), create_time=1.0)]
        with mock.patch.object(snapshot, "_relay_state", lambda: "RUNNING"), \
                mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.ALIVE, rows3)), \
                mock.patch.object(redbutton, "_okww_python_alive", lambda: False):
            out3: dict = {}
            snapshot._runtime(out3)
        check("Endfield.exe 识别正常", out3["程序"]["Endfield"], True)

        snapshot._okww_alive.update(at=None, alive=None)
        with mock.patch.object(snapshot, "_relay_state", lambda: "RUNNING"), \
                mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.UNKNOWN, [])), \
                mock.patch.object(redbutton, "_okww_python_alive", lambda: False):
            out4: dict = {}
            snapshot._runtime(out4)
        check("winproc UNKNOWN 不伪造全 False 程序表", "程序" in out4, False)

        with snapshot.no_process_query():
            with snapshot.no_process_query():
                check("嵌套 no_process_query 生效", getattr(snapshot._no_query, "on", False), True)
            check("内层退出后外层仍生效", getattr(snapshot._no_query, "on", False), True)
        check("外层退出后恢复", getattr(snapshot._no_query, "on", False), False)
    finally:
        snapshot._okww_alive.clear()
        snapshot._okww_alive.update(saved_cache)


def _part_blocker02_cos_cmd_and_dual_write():
    """BLOCKER-02 混合通道实测：cmd_id 跨通道去重、48h/7d 离线 COS 补收与 DELETE、42908 退避补收、Quota 告警与 order-now.sh 双写。"""
    import http.server
    import io
    import json
    import logging
    import os
    import re
    import subprocess
    import threading
    import time
    import types
    import urllib.error
    import urllib.request

    from ark_relay.features import phone

    PIN = "9527"

    class _MemCmdCos:
        """内存模拟 ark-diag-1315873325 诊断桶，记录每次 LIST / GET / DELETE 行为。"""

        def __init__(self):
            self.objects: dict[str, bytes] = {}
            self.list_calls: list[float] = []
            self.deleted: list[str] = []

        def put_cmd(self, ts: int, cmd_id: str, body: dict, *, pin: str = PIN) -> str:
            key = f"cmd/{ts}-{cmd_id}.json"
            raw = json.dumps(
                {"v": 1, "kind": "cmd", "pin": pin, "ts": ts, "cmd_id": cmd_id, "body": body},
                ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
            self.objects[key] = raw
            return key

        def list_objects(self, prefix: str = "", *, max_keys: int = 1000, timeout: float = 20) -> list[str]:
            self.list_calls.append(phone.time.time())
            return sorted(k for k in self.objects if k.startswith(prefix))

        def get_object(self, key: str, timeout: float = 20) -> "bytes | None":
            return self.objects.get(key)

        def delete_object(self, key: str, timeout: float = 20) -> bool:
            self.deleted.append(key)
            self.objects.pop(key, None)
            return True

    class _FakeResp(io.BytesIO):
        def __init__(self, data: bytes, status: int = 200):
            super().__init__(data)
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    print("[1. 同一指令先经 ntfy 收到、下次开机再由 COS cmd/* 拉到同 cmd_id → 严格只执行 1 次并清理 COS]")
    sd1 = tmpdir("b02-dedup-")
    cos1 = _MemCmdCos()
    now1 = int(time.time())
    cid1 = f"{now1 * 1000}-a1b2c3d4"
    env_raw1 = json.dumps(
        {"v": 1, "kind": "cmd", "pin": PIN, "ts": now1, "cmd_id": cid1,
         "body": {"action": "skip_shutdown", "on": True}},
        ensure_ascii=False, separators=(",", ":"),
    )
    ntfy_line1 = json.dumps(
        {"id": "ntfy-id-001", "time": now1, "event": "message", "message": env_raw1},
        ensure_ascii=False,
    ) + "\n"
    cos_key1 = cos1.put_cmd(now1, cid1, {"action": "skip_shutdown", "on": True})

    saved_urllib = phone.urllib
    ntfy_reply = [ntfy_line1.encode("utf-8")]
    phone.urllib = types.SimpleNamespace(
        request=types.SimpleNamespace(
            Request=urllib.request.Request,
            urlopen=lambda req, timeout=None: _FakeResp(ntfy_reply[0]),
        ),
        error=urllib.error,
    )
    try:
        # 第一次开机：ntfy 收到该指令（未挂 cmd_cos，模拟在线/上次开机经 ntfy 收到）
        box_a = phone.Mailbox("topic-b02", PIN, sd1)
        cmds_a = box_a.fetch()
        check("首次经 ntfy 收到 1 条指令且带上 cmd_id",
              (len(cmds_a), cmds_a[0].get("action"), cmds_a[0]["_meta"].get("cmd_id")),
              (1, "skip_shutdown", cid1))
        # 下次开机：ntfy 缓存已空，但 COS cmd/* 上留着同 cmd_id 对象
        ntfy_reply[0] = b""
        box_b = phone.Mailbox("topic-b02", PIN, sd1, cmd_cos=cos1)
        cmds_b = box_b.fetch()
        check("下次开机 COS 拉到同 cmd_id：严格不重复执行（0 条）", cmds_b, [])
        check("重复 COS 对象被立即 DELETE 清理", (cos_key1 in cos1.deleted, cos_key1 in cos1.objects), (True, False))

        # 反向场景：开机 ntfy 失败，COS 先补收并执行；稍后 ntfy 恢复重放同 cmd_id -> 严格只执行 1 次
        sd_rev = tmpdir("b02-rev-")
        cos_rev = _MemCmdCos()
        cid_rev = f"{now1 * 1000}-deadbeef"
        k_rev = cos_rev.put_cmd(now1, cid_rev, {"action": "tacet_shots", "on": False})
        ntfy_fail = [True]

        def _open_rev(req, timeout=None):
            if ntfy_fail[0]:
                raise urllib.error.URLError("ntfy timeout")
            raw_r = json.dumps(
                {"v": 1, "kind": "cmd", "pin": PIN, "ts": now1, "cmd_id": cid_rev,
                 "body": {"action": "tacet_shots", "on": False}},
                ensure_ascii=False, separators=(",", ":"),
            )
            line_r = json.dumps({"id": "ntfy-late-9", "time": now1, "event": "message", "message": raw_r}) + "\n"
            return _FakeResp(line_r.encode("utf-8"))

        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=_open_rev),
            error=urllib.error,
        )
        box_rev = phone.Mailbox("topic-rev", PIN, sd_rev, cmd_cos=cos_rev)
        got_boot = box_rev.fetch()
        check("ntfy 开机失败时 COS 仍成功补收并立即删对象",
              (len(got_boot), got_boot[0]["action"], k_rev in cos_rev.deleted),
              (1, "tacet_shots", True))
        ntfy_fail[0] = False
        got_late = box_rev._read_backlog()
        check("ntfy 恢复后重放同 cmd_id：被去重拦截 0 重复执行", got_late, [])

        print("\n[2. 关机 48 小时后（>24h <7d）COS cmd/* 指令 → 100% 补收执行并 DELETE；超 7 天清理不执行]")
        sd2 = tmpdir("b02-48h-")
        cos2 = _MemCmdCos()
        t_48h = now1 - 48 * 3600
        t_8d = now1 - 8 * 24 * 3600
        cid_48h = f"{t_48h * 1000}-48484848"
        cid_8d = f"{t_8d * 1000}-88888888"
        k_48h = cos2.put_cmd(t_48h, cid_48h, {"action": "set_master", "confirmed": True, "game": "鸣潮"})
        k_8d = cos2.put_cmd(t_8d, cid_8d, {"action": "skip_shutdown", "on": True})
        k_other_pin = cos2.put_cmd(t_48h, f"{t_48h * 1000}-ffffffff", {"action": "estop"}, pin="0000")
        # 即使 ntfy 返回 48h 旧信封被 24h MAX_AGE 丢弃，也绝不能把 cmd_id 标死挡住 COS 7 天补收
        ntfy_48h = json.dumps({
            "id": "ntfy-old-48h", "time": t_48h, "event": "message",
            "message": cos2.objects[k_48h].decode("utf-8"),
        }) + "\n"
        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(
                Request=urllib.request.Request,
                urlopen=lambda req, timeout=None: _FakeResp(ntfy_48h.encode("utf-8")),
            ),
            error=urllib.error,
        )
        box2 = phone.Mailbox("topic-48h", PIN, sd2, cmd_cos=cos2)
        box2._defer_cos_delete = True  # 模拟生产 _start_phone_channel：执行后再显式 ack_cos_cmd 删除
        cmds_48h = box2.fetch()
        check("48 小时离线指令 100% 补收（超 7 天与错 PIN 被过滤）",
              [(c["action"], c["_meta"].get("cmd_id"), c["_meta"].get("via")) for c in cmds_48h],
              [("set_master", cid_48h, "cos")])
        check("超 7 天过期与错 PIN COS 对象均已被立即 DELETE，有效 48h 指令延迟待执行后删",
              (k_8d in cos2.deleted, k_other_pin in cos2.deleted, k_other_pin in cos2.objects, k_48h in cos2.objects),
              (True, True, False, True))
        # 验证 CmdQueue.cmd_expired 对 COS 通道给 7 天，对 ntfy 通道仍给 24 小时
        check("CmdQueue 48h COS 指令不过期，48h ntfy 指令仍过期",
              (phone.cmd_expired({"body": cmds_48h[0], "queued": now1}, now=now1),
               phone.cmd_expired({"body": {"action": "x", "_meta": {"sent": t_48h, "via": "live"}}, "queued": now1}, now=now1)),
              (False, True))
        check("执行后调用 ack_cos_cmd 立即删除云端 48h 指令对象",
              (box2.ack_cos_cmd(cmds_48h[0]), k_48h in cos2.deleted, k_48h in cos2.objects),
              (True, True, False))

        print("\n[3. 在线 ntfy 42908 断流态触发 30s→60s→120s 退避 COS cmd/* 补收；在线正常时 0 次轮询 COS]")
        sd3 = tmpdir("b02-42908-")
        cos3 = _MemCmdCos()
        fake_now = [1_795_827_000.0]
        saved_time = phone.time
        fake_time_mod = types.SimpleNamespace(
            time=lambda: fake_now[0],
            sleep=lambda s: None,
            gmtime=time.gmtime,
            strftime=time.strftime,
        )
        phone.time = fake_time_mod
        try:
            # 3a. 在线 ntfy 健康连接（收到 keepalive 后正常退出）：0 次 COS LIST
            stop_healthy = [False]
            healthy_lines = [json.dumps({"id": "k1", "time": int(fake_now[0]), "event": "keepalive"}).encode() + b"\n"]

            class _HealthyStream:
                def __iter__(self):
                    for ln in healthy_lines:
                        yield ln
                    stop_healthy[0] = True

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            phone.urllib = types.SimpleNamespace(
                request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda req, timeout=None: _HealthyStream()),
                error=urllib.error,
            )
            box3_ok = phone.Mailbox("topic-ok", PIN, sd3, cmd_cos=cos3)
            box3_ok.listen(lambda b: None, lambda: stop_healthy[0])
            check("在线 ntfy 正常连接时 0 次轮询 COS", cos3.list_calls, [])

            # 3b. 在线遇到 42908 断流：验证 30s -> 60s -> 120s 退避触发 COS 补收并执行后立即 DELETE
            sd3b = tmpdir("b02-42908-backoff-")
            cos3b = _MemCmdCos()
            ran_429: list[dict] = []
            cmd_added = [False]
            cid_429 = f"{int(fake_now[0]) * 1000}-42908abc"
            k_429: list[str] = []

            def _open_429(req, timeout=None):
                body = b'{"code":42908,"http":429,"error":"daily message quota reached"}'
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(body))

            phone.urllib = types.SimpleNamespace(
                request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=_open_429),
                error=urllib.error,
            )
            box3b = phone.Mailbox("topic-429", PIN, sd3b, cmd_cos=cos3b)
            t_start = fake_now[0]

            def _advance(sec):
                fake_now[0] += sec
                # 第 210 秒（第 3 次退避检查前）模拟手机端经 cos-only 写入一条新指令
                if not cmd_added[0] and fake_now[0] - t_start >= 200:
                    cmd_added[0] = True
                    k_429.append(cos3b.put_cmd(int(fake_now[0]), cid_429, {"action": "skip_shutdown", "on": True}))

            box3b._sleep = _advance
            box3b.listen(lambda b: ran_429.append(b), lambda: fake_now[0] - t_start >= 245)
            rel_calls = [round(t - t_start) for t in cos3b.list_calls]
            check("42908 断流触发 30s -> 60s -> 120s 退避序列（且第 3 次命中后重置为 +30s）",
                  rel_calls, [30, 90, 210, 240])
            check("42908 触发 quota.full() 标记", box3b.quota.full(), True)
            check("退避 COS 补收成功执行指令并立即 DELETE",
                  (len(ran_429), ran_429[0]["action"], k_429[0] in cos3b.deleted, k_429[0] in cos3b.objects),
                  (1, "skip_shutdown", True, False))
        finally:
            phone.time = saved_time
    finally:
        phone.urllib = saved_urllib

    print("\n[4. Quota.read / _write 不再静默吞异常]")
    q_warns: list[str] = []

    class _QCap(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                q_warns.append(record.getMessage())

    qh = _QCap()
    phone.log.addHandler(qh)
    try:
        qdir = tmpdir("b02-quota-")
        q = phone.Quota(qdir)
        check("文件不存在（新一天）静默返回空字典", (q.read(), q_warns), ({}, []))
        q._file().write_text("{broken-json", encoding="utf-8")
        check("损坏 JSON 返回空字典且输出 WARNING 不静默吞错",
              (q.read(), any("账本读不出来" in m for m in q_warns)), ({}, True))
        q_warns.clear()
        not_a_dir = tmpdir("b02-qfile-") / "file"
        not_a_dir.write_text("x", encoding="utf-8")
        phone.Quota(not_a_dir / "sub")._write({"hb": 1})
        check("写入失败输出 WARNING 不静默吞错", any("账本写不进去" in m for m in q_warns), True)
    finally:
        phone.log.removeHandler(qh)

    print("\n[5. scripts/mac/order-now.sh 真实 loopback HTTP 双写实测（字节对齐 BLOCKER-02 & D213）]")
    if os.name == "posix":
        repo_root = Path(__file__).resolve().parents[2]
        order_script = repo_root / "scripts" / "mac" / "order-now.sh"
        reqs: list[dict] = []
        resp_codes = {"POST": 200, "PUT": 200}
        resp_bodies = {"POST": b"{}", "PUT": b"{}"}

        class _StubHandler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                body_bytes = self.rfile.read(n)
                reqs.append({
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body_bytes,
                })
                code = resp_codes.get(self.command, 200)
                out = resp_bodies.get(self.command, b"{}")
                self.send_response(code)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_POST(self):
                self._handle()

            def do_PUT(self):
                self._handle()

            def log_message(self, fmt, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            home = tmpdir("b02-ordernow-")
            cfg_dir = home / ".config" / "ark"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "push.env").write_text("ARK_PHONE_TOPIC=dual-topic\nARK_PHONE_PIN=9527\n", encoding="utf-8")
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            env = {
                **os.environ,
                "HOME": str(home),
                "ARK_NTFY_BASE": base,
                "ARK_CMD_COS_BASE": base,
                "ARK_ACTION_LOG": "/dev/null",
                "MAC_PY": sys.executable,
            }
            payload = json.dumps({"action": "tacet_shots", "on": False})
            # 5a. 双通道均 200：字节级一致信封 + 匿名只写头 + cmd/<ts>-<cmd_id>.json
            r_ok = subprocess.run(["bash", str(order_script), "--no-abort", payload],
                                  capture_output=True, text=True, env=env, timeout=20)
            check("order-now.sh 双写退出码 0", r_ok.returncode, 0)
            post_r = next(x for x in reqs if x["method"] == "POST")
            put_r = next(x for x in reqs if x["method"] == "PUT")
            check("ntfy POST 与 COS PUT 收到字节完全一致的信封", post_r["body"], put_r["body"])
            env_obj = json.loads(put_r["body"].decode("utf-8"))
            cid_out = str(env_obj.get("cmd_id") or "")
            check("信封字段与 cmd_id 格式（<13位ms>-<8位hex>）严格对齐 E1",
                  (env_obj.get("v"), env_obj.get("kind"), env_obj.get("pin"),
                   bool(re.match(r"^\d{13}-[0-9a-f]{8}$", cid_out)),
                   env_obj.get("body")),
                  (1, "cmd", "9527", True, {"action": "tacet_shots", "on": False}))
            check("COS PUT 路径、匿名零密钥与防覆盖头严格对齐 BLOCKER-02 & D213",
                  (post_r["path"], put_r["path"],
                   put_r["headers"].get("content-type"),
                   put_r["headers"].get("x-cos-forbid-overwrite"),
                   "authorization" in put_r["headers"]),
                  ("/dual-topic", f"/cmd/{env_obj['ts']}-{cid_out}.json", "application/json", "true", False))
            # 5b. ntfy 429 + COS 200 -> 仍成功（经云端 COS 补收）
            resp_codes.update(POST=429, PUT=200)
            r_cos_only = subprocess.run(["bash", str(order_script), "--no-abort", payload],
                                        capture_output=True, text=True, env=env, timeout=20)
            check("ntfy 429 但 COS 200 仍成功", (r_cos_only.returncode, "COS 补收" in r_cos_only.stdout), (0, True))
            # 5c. ntfy 503 + COS 409 FileAlreadyExists -> 覆盖冲突码算幂等已落盘成功
            resp_codes.update(POST=503, PUT=409)
            resp_bodies.update(PUT=b"<Error><Code>FileAlreadyExists</Code></Error>")
            r_409 = subprocess.run(["bash", str(order_script), "--no-abort", payload],
                                   capture_output=True, text=True, env=env, timeout=20)
            check("COS 409 FileAlreadyExists 幂等落盘算成功", r_409.returncode, 0)
            # 5c-2. ntfy 429 + COS 409 OperationAborted -> 非覆盖冲突码必须判失败
            resp_codes.update(POST=429, PUT=409)
            resp_bodies.update(POST=b'{"code":42908}', PUT=b"<Error><Code>OperationAborted</Code></Error>")
            r_409_bad = subprocess.run(["bash", str(order_script), "--no-abort", payload],
                                       capture_output=True, text=True, env=env, timeout=20)
            check("COS 409 OperationAborted 严禁判成功（非零退出）",
                  (r_409_bad.returncode != 0, "经云端 COS 补收" not in r_409_bad.stdout), (True, True))
            # 5d. 双通道均失败 -> 退出码非 0
            resp_codes.update(POST=502, PUT=403)
            resp_bodies.update(POST=b"{}", PUT=b"{}")
            r_both_fail = subprocess.run(["bash", str(order_script), "--no-abort", payload],
                                         capture_output=True, text=True, env=env, timeout=20)
            check("双通道均失败时退出非 0 且报双码",
                  (r_both_fail.returncode != 0, "502" in r_both_fail.stderr and "403" in r_both_fail.stderr),
                  (True, True))
        finally:
            srv.shutdown()
            srv.server_close()


def _part_wire_audit_h1_m1_m2_m3_low():  # noqa: C901
    """双端协议审计回归：H1 在线 COS 兜底巡检、M1 在线删副本/垃圾清理/非阻塞开机、M2 12h/7d/仅实时 TTL、M3 跨通道防乱序覆盖、Low 项（60s 超时/Inbox 404 零重试/COS_REGION 覆盖）。"""
    import io
    import json
    import logging
    import os
    import subprocess
    import threading
    import time
    import types
    import urllib.error
    import urllib.request

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                "win32con", "win32file", "servicemanager", "win32process",
                "win32security", "win32ts", "win32profile", "wmi", "pythoncom",
                "win32com", "win32com.client")

    import boot_stages
    from ark_relay.features import phone

    PIN = "9527"
    now = int(time.time())

    class _MemCos:
        def __init__(self):
            self.o: dict[str, bytes] = {}
            self.lists = 0
            self.gets: list[str] = []
            self.dels: list[str] = []
            self._lock = threading.Lock()

        def put_raw(self, key: str, raw: bytes) -> str:
            with self._lock:
                self.o[key] = raw
            return key

        def put_cmd(self, ts: int, cid: str, body: dict, *, pin: str = PIN, kind: str = "cmd") -> str:
            key = f"cmd/{ts}-{cid}.json"
            raw = json.dumps(
                {"v": 1, "kind": kind, "pin": pin, "ts": ts, "cmd_id": cid, "body": body},
                ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")
            return self.put_raw(key, raw)

        def list_objects(self, prefix: str = "", **kw) -> list[str]:
            with self._lock:
                self.lists += 1
                return sorted(k for k in self.o if k.startswith(prefix))

        def get_object(self, key: str, **kw) -> "bytes | None":
            with self._lock:
                self.gets.append(key)
                return self.o.get(key)

        def delete_object(self, key: str, **kw) -> bool:
            with self._lock:
                self.dels.append(key)
                self.o.pop(key, None)
                return True

    def _env_str(ts: int, cid: str, body: dict, *, pin: str = PIN) -> str:
        return json.dumps(
            {"v": 1, "kind": "cmd", "pin": pin, "ts": ts, "cmd_id": cid, "body": body},
            ensure_ascii=False, separators=(",", ":"),
        )

    def _ntfy_line(mid: str, ts: int, raw: str) -> str:
        return json.dumps({"id": mid, "time": ts, "event": "message", "message": raw}, ensure_ascii=False)

    class _Stream:
        def __init__(self, lines: list[str], stop_flag=None):
            self._lines = lines
            self._stop = stop_flag

        def __iter__(self):
            for ln in self._lines:
                yield (ln + "\n").encode("utf-8")
            if self._stop is not None:
                self._stop[0] = True

        def read(self):
            return "".join(ln + "\n" for ln in self._lines).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    saved_urllib = phone.urllib
    saved_sweep = phone.COS_ONLINE_SWEEP_SEC
    try:
        print("[H1：手机侧 42908 仅写 COS、本机 ntfy 长连接健康 → 在线每 60s 巡检 COS 补收并执行]")
        # H1a：复现审计 R1（100 条 45s keepalive，本机 ntfy 健康且未满额）
        cos_r1 = _MemCos()
        cid_r1 = f"{now * 1000}-0000aaaa"
        k_r1 = cos_r1.put_cmd(now, cid_r1, {"action": "run_now", "confirmed": True, "queue": "早班"})
        box_r1 = phone.Mailbox("t-h1", PIN, tmpdir("h1-r1-"), cmd_cos=cos_r1)
        ran_r1: list[dict] = []
        stop_r1 = [False]
        lines_r1 = [json.dumps({"id": f"k{i}", "time": now + 45 * i, "event": "keepalive"}) for i in range(100)]
        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: _Stream(lines_r1, stop_r1)),
            error=urllib.error,
        )
        box_r1.listen(ran_r1.append, lambda: stop_r1[0])
        box_r1.close()
        check("R1：本机 ntfy 健康且 quota 未满时在线巡检 COS 并执行 run_now",
              (box_r1.quota.full(), len(ran_r1), ran_r1[0]["action"] if ran_r1 else "", k_r1 in cos_r1.dels),
              (False, 1, "run_now", True))
        check("R1：4455 秒内 LIST 次数严格有界（不超过 1 次/60s）",
              1 <= cos_r1.lists <= 75, True)

        # H1b：真实阻塞长连接 + 短 COS_ONLINE_SWEEP_SEC：后台巡检线程不打断 SSE，且 stop 秒退
        cos_bg = _MemCos()
        k_bg = cos_bg.put_cmd(now + 1, f"{(now + 1) * 1000}-bbbb0001", {"action": "skip_shutdown", "on": True})
        box_bg = phone.Mailbox("t-h1-bg", PIN, tmpdir("h1-bg-"), cmd_cos=cos_bg)
        ran_bg: list[dict] = []
        stop_bg = threading.Event()
        got_bg = threading.Event()
        stream_breaks = {"n": 0}

        class _BlockingStream:
            def __iter__(self):
                yield (json.dumps({"id": "o1", "time": now, "event": "open"}) + "\n").encode("utf-8")
                stop_bg.wait(5.0)
                stream_breaks["n"] += 1

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def close(self):
                stop_bg.set()

        phone.COS_ONLINE_SWEEP_SEC = 0.08
        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: _BlockingStream()),
            error=urllib.error,
        )
        th_bg = threading.Thread(
            target=lambda: box_bg.listen(lambda b: (ran_bg.append(b), got_bg.set()), stop_bg.is_set),
            daemon=True,
        )
        th_bg.start()
        check("阻塞长连接期间后台兜底巡检 1 秒内拾取 COS-only 指令", got_bg.wait(2.0), True)
        t_stop = time.monotonic()
        stop_bg.set()
        box_bg.close()
        th_bg.join(2.0)
        check("不打断原 SSE 流且停机不阻塞",
              (not th_bg.is_alive(), time.monotonic() - t_stop < 1.0, len(ran_bg), k_bg in cos_bg.dels),
              (True, True, 1, True))
        phone.COS_ONLINE_SWEEP_SEC = saved_sweep

        print("\n[M1：在线 ntfy 执行后异步删 COS 副本（防 SEEN_KEEP=2000 溢出重放）+ 垃圾/错 PIN 清理 + 非阻塞开机]")
        # M1a：复现审计 R2（2001 条在线 ntfy 指令，溢出 SEEN_KEEP=2000）
        cos_r2 = _MemCos()
        sd_r2 = tmpdir("m1-r2-")
        box_r2 = phone.Mailbox("t-m1-r2", PIN, sd_r2, cmd_cos=cos_r2)
        ran_r2: list[dict] = []
        for i in range(2001):
            ts_i = now - 20 * 3600 + i * 30
            cid_i = f"{ts_i * 1000}-{i:08x}"
            body_i = ({"action": "set_master", "confirmed": True, "game": "MAA", "path": "关卡", "value": "旧"}
                      if i == 0 else {"action": "watch"})
            raw_i = _env_str(ts_i, cid_i, body_i)
            cos_r2.put_raw(f"cmd/{ts_i}-{cid_i}.json", raw_i.encode("utf-8"))
            box_r2._handle_stream_line(_ntfy_line(f"n{i}", ts_i, raw_i), ran_r2.append)
        check("2001 条在线指令 COS 副本全部异步删净",
              (box_r2.flush_cos_cleanup(5.0), len(cos_r2.dels), len(cos_r2.o)),
              (True, 2001, 0))
        box_r2.close()
        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: _Stream([])),
            error=urllib.error,
        )
        again_r2 = phone.Mailbox("t-m1-r2", PIN, sd_r2, cmd_cos=cos_r2).fetch()
        check("R2：SEEN_KEEP=2000 溢出后下次开机 0 重放", again_r2, [])

        # M1b：畸形 JSON / null / 数组 / 错 PIN / 非 cmd / 坏 ts / 坏 gz 全部一次删净；路径穿越键不读不删
        cos_junk = _MemCos()
        junk_keys = [
            cos_junk.put_raw("cmd/1-empty.json", b""),
            cos_junk.put_raw("cmd/2-null.json", b"null"),
            cos_junk.put_raw("cmd/3-badjson.json", b"{bad"),
            cos_junk.put_raw("cmd/4-array.json", b"[1,2]"),
            cos_junk.put_raw("cmd/5-badts.json", json.dumps({"v": 1, "kind": "cmd", "pin": PIN, "ts": "oops", "body": {}}).encode()),
            cos_junk.put_raw("cmd/6-boolts.json", json.dumps({"v": 1, "kind": "cmd", "pin": PIN, "ts": True, "body": {}}).encode()),
            cos_junk.put_cmd(now, "bad-pin-1", {"action": "skip_shutdown"}, pin="0000"),
            cos_junk.put_cmd(now, "state-obj-1", {"at": 1}, kind="state"),
            cos_junk.put_raw("cmd/9-badgz.json", json.dumps({"v": 1, "kind": "cmd", "pin": PIN, "ts": now, "gz": "not-base64"}).encode()),
        ]
        trav_key = cos_junk.put_raw("cmd/../state/keep.json", b'{"secret":true}')
        out_j1, _, err_j1 = phone.fetch_cos_cmds(cos_junk, PIN, set(), now=now)
        check("垃圾与错 PIN 0 执行且 100% 一次删净",
              (err_j1, out_j1, all(k in cos_junk.dels for k in junk_keys)),
              ("", [], True))
        check("路径穿越键 cmd/../ 绝不读取也绝不删除",
              (trav_key in cos_junk.o, trav_key in cos_junk.gets, trav_key in cos_junk.dels),
              (True, False, False))
        gets_before_2nd = len(cos_junk.gets)
        out_j2, _, _ = phone.fetch_cos_cmds(cos_junk, PIN, set(), now=now)
        check("第二轮巡检 0 次重复 GET（无残留垃圾）", (out_j2, len(cos_junk.gets) - gets_before_2nd), ([], 0))

        # M1c：_start_phone_channel 开机补收不阻塞 ntfy 长连接监听线程启动
        fetch_gate = threading.Event()
        fetch_entered = threading.Event()
        listen_started = threading.Event()

        class _SlowBootBox:
            def __init__(self, topic, pin, state_dir, cos=None):
                self.topic, self.cos, self.enabled = topic, cos, True
                self.quota = phone.Quota(state_dir)
                self.last_error, self.last_route = "", ""
                self._boot_async = False

            def publish(self, body):
                return True

            def fetch(self):
                fetch_entered.set()
                fetch_gate.wait(5.0)
                return []

            def listen(self, on_cmd, stop, **kw):
                listen_started.set()

            def report(self):
                return {"connected": True, "down_since": None, "drops": [], "backlog_missed": False,
                        "backlog_why": "", "backlog_late": None}

        class _QuietHb:
            def __init__(self, *a, **k):
                pass

            def loop(self, stop):
                return None

            def watch(self):
                pass

            def cos_report(self):
                return {"cos": False}

        saved_boot = (phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas)
        phone.Mailbox, phone.Heartbeat = _SlowBootBox, _QuietHb
        phone.state_payload = lambda c, d: {"at": 1}
        boot_stages.ensure_automas = lambda *a, **k: True
        try:
            sd_nb = tmpdir("m1-nonblock-")
            cfg_nb = types.SimpleNamespace(phone_topic="t-nb", phone_pin=PIN, state_dir=sd_nb,
                                           cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="")
            t0_nb = time.monotonic()
            phone._start_phone_channel(
                types.SimpleNamespace(stop_event=None), cfg_nb,
                types.SimpleNamespace(scripts_running=lambda: False),
                types.SimpleNamespace(send=lambda *a, **k: []),
                logging.getLogger("ark.test_phone"),
            )
            elapsed_nb = time.monotonic() - t0_nb
            check("fetch 阻塞时 _start_phone_channel 立刻返回且 listen 立即启动",
                  (elapsed_nb < 0.5, listen_started.wait(1.0), fetch_entered.wait(1.0)),
                  (True, True, True))
        finally:
            fetch_gate.set()
            phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas = saved_boot

        print("\n[M2：动作分级 TTL（即时开跑 12h / 配置排班 7d / 仅实时绝不开机重放）]")
        cos_ttl = _MemCos()
        t_3d = now - 3 * 86400
        t_6h = now - 6 * 3600
        t_13h = now - 13 * 3600
        k_run_3d = cos_ttl.put_cmd(t_3d, f"{t_3d * 1000}-r4000001", {"action": "run_now", "confirmed": True, "queue": "早班"})
        k_farm_13h = cos_ttl.put_cmd(t_13h, f"{t_13h * 1000}-r4000002", {"action": "echo_farm", "confirmed": True, "boss": 1})
        k_run_6h = cos_ttl.put_cmd(t_6h, f"{t_6h * 1000}-r4000003", {"action": "run_now", "confirmed": True, "queue": "早班"})
        k_cfg_3d = cos_ttl.put_cmd(t_3d, f"{t_3d * 1000}-r4000004", {"action": "set_master", "confirmed": True, "game": "鸣潮", "path": "x", "value": 1})
        k_watch_1h = cos_ttl.put_cmd(now - 3600, f"{(now - 3600) * 1000}-r4000005", {"action": "watch"})
        out_ttl, _, _ = phone.fetch_cos_cmds(cos_ttl, PIN, set(), now=now)
        kept_ttl = phone.boot_backlog(out_ttl, phone.log, started=now)
        check("R4：3 天前 run_now / 13h echo_farm / 1h watch 丢弃并删净；6h run_now 与 3 天配置保留",
              (sorted(b["action"] for b in kept_ttl),
               k_run_3d in cos_ttl.dels, k_farm_13h in cos_ttl.dels, k_watch_1h in cos_ttl.dels,
               k_run_6h in cos_ttl.dels, k_cfg_3d in cos_ttl.dels),
              (["run_now", "set_master"], True, True, True, True, True))
        # 直接喂给 boot_backlog 的超 12h run_now 也会被拦截
        check("boot_backlog 独立兜底拦截 3 天前 run_now",
              phone.boot_backlog([{"action": "run_now", "_meta": {"sent": t_3d, "via": "cos"}}], phone.log, started=now),
              [])
        # CmdQueue.cmd_expired 对 COS run_now 用 12h，对 COS set_master 用 7d
        check("cmd_expired：COS 13h echo_farm_until 过期，COS 3d set_master 不过期",
              (phone.cmd_expired({"body": {"action": "echo_farm_until", "_meta": {"sent": t_13h, "via": "cos"}}, "queued": now}, now=now),
               phone.cmd_expired({"body": {"action": "set_master", "_meta": {"sent": t_3d, "via": "cos"}}, "queued": now}, now=now)),
              (True, False))

        print("\n[M3：跨通道防乱序覆盖（R3：B新 先执行后，旧 A旧 不得把新值盖回旧值）]")
        raw_a = _env_str(now - 120, "A-1", {"action": "set_master", "confirmed": True, "game": "MAA", "path": "关卡", "value": "A旧"})
        raw_b = _env_str(now - 60, "B-1", {"action": "set_master", "confirmed": True, "game": "MAA", "path": "关卡", "value": "B新"})
        # R3a：COS 先执行 B新，随后 ntfy 重放 A旧 与 B新
        cos_r3a = _MemCos()
        cos_r3a.put_raw(f"cmd/{now - 60}-B-1.json", raw_b.encode("utf-8"))
        box_r3a = phone.Mailbox("t-r3a", PIN, tmpdir("m3-r3a-"), cmd_cos=cos_r3a)
        got_r3a: list[str] = []
        box_r3a._drain_cos_fallback(lambda x: got_r3a.append(x["value"]))
        box_r3a._handle_stream_line(_ntfy_line("nA", now - 120, raw_a), lambda x: got_r3a.append(x["value"]))
        box_r3a._handle_stream_line(_ntfy_line("nB", now - 60, raw_b), lambda x: got_r3a.append(x["value"]))
        box_r3a.flush_cos_cleanup(2.0)
        box_r3a.close()
        check("R3a（COS B新 → ntfy A旧）：只执行 B新，A旧被拦截", got_r3a, ["B新"])

        # R3b：ntfy 先执行 B新，随后 COS 扫到 A旧 → A旧不执行且被 DELETE
        cos_r3b = _MemCos()
        k_a_old = cos_r3b.put_raw(f"cmd/{now - 120}-A-1.json", raw_a.encode("utf-8"))
        box_r3b = phone.Mailbox("t-r3b", PIN, tmpdir("m3-r3b-"), cmd_cos=cos_r3b)
        got_r3b: list[str] = []
        box_r3b._handle_stream_line(_ntfy_line("nB", now - 60, raw_b), lambda x: got_r3b.append(x["value"]))
        box_r3b._drain_cos_fallback(lambda x: got_r3b.append(x["value"]))
        box_r3b.flush_cos_cleanup(2.0)
        box_r3b.close()
        check("R3b（ntfy B新 → COS A旧）：只执行 B新 且 A旧副本被清理",
              (got_r3b, k_a_old in cos_r3b.dels, k_a_old in cos_r3b.o),
              (["B新"], True, False))

        # 同秒毫秒级先后 + skip_today / unskip_today 共用目标键
        cos_r3c = _MemCos()
        box_r3c = phone.Mailbox("t-r3c", PIN, tmpdir("m3-r3c-"), cmd_cos=cos_r3c)
        got_r3c: list[str] = []
        raw_unskip = _env_str(now - 10, f"{(now - 10) * 1000 + 800}-11111111", {"action": "unskip_today", "queue": "晚班"})
        raw_skip = _env_str(now - 10, f"{(now - 10) * 1000 + 100}-22222222", {"action": "skip_today", "queue": "晚班"})
        box_r3c._handle_stream_line(_ntfy_line("u1", now - 10, raw_unskip), lambda x: got_r3c.append(x["action"]))
        box_r3c._handle_stream_line(_ntfy_line("s1", now - 10, raw_skip), lambda x: got_r3c.append(x["action"]))
        box_r3c.flush_cos_cleanup(2.0)
        box_r3c.close()
        check("同秒毫秒级与 skip/unskip 共用主键：旧 skip 不覆写新 unskip", got_r3c, ["unskip_today"])

        print("\n[Low：满额读超时 60s（>45s keepalive）、Inbox COS 404 零重试、order-now.sh 支持 COS_REGION 覆盖]")
        # Low-L2：满额时读超时为 60s（>45s keepalive）
        seen_timeouts: list = []
        sd_to = tmpdir("low-timeout-")
        box_to = phone.Mailbox("t-to", PIN, sd_to, cmd_cos=_MemCos())
        box_to.quota.mark_full("test")
        stop_to = [False]

        def _open_cap_timeout(req, timeout=None):
            seen_timeouts.append(timeout)
            return _Stream([json.dumps({"id": "k", "time": now, "event": "keepalive"})], stop_to)

        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=_open_cap_timeout),
            error=urllib.error,
        )
        box_to.listen(lambda b: None, lambda: stop_to[0])
        box_to.close()
        check("满额且配有 COS 桶时 ntfy 读超时为 60s（>45s keepalive）", seen_timeouts, [60])

        # Low-L6：Inbox 遇到 COS 404 不白等 9 秒重试；遇到 503 照常重试
        saved_cos_client = phone._cos_client
        saved_sleep = phone.time.sleep
        saved_fb = os.environ.get(phone.GITHUB_FALLBACK_ENV)
        sleeps: list[float] = []
        cos_hits = {"n": 0}
        try:
            os.environ.pop(phone.GITHUB_FALLBACK_ENV, None)
            phone._cos_client = lambda: _FakeInboxCos()
            phone.time.sleep = sleeps.append

            def _open_404(req, timeout=None):
                cos_hits["n"] += 1
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

            phone.urllib = types.SimpleNamespace(
                request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=_open_404),
                error=urllib.error,
            )
            res_404 = phone._fetch(phone.DEFAULT_URL)
            check("Inbox COS 404：0 次重试、0 秒等待、仅请求 1 次",
                  (res_404, cos_hits["n"], sleeps), (None, 1, []))

            sleeps.clear()
            cos_hits["n"] = 0

            def _open_503(req, timeout=None):
                cos_hits["n"] += 1
                raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b""))

            phone.urllib = types.SimpleNamespace(
                request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=_open_503),
                error=urllib.error,
            )
            res_503 = phone._fetch(phone.DEFAULT_URL)
            check("Inbox COS 503：仍按 3 轮退避重试（3s + 6s）",
                  (res_503, cos_hits["n"], sleeps), (None, 3, [3, 6]))
        finally:
            phone._cos_client = saved_cos_client
            phone.time.sleep = saved_sleep
            if saved_fb is None:
                os.environ.pop(phone.GITHUB_FALLBACK_ENV, None)
            else:
                os.environ[phone.GITHUB_FALLBACK_ENV] = saved_fb

        # Low-L3：scripts/mac/order-now.sh 支持 COS_REGION 环境变量覆盖
        if os.name == "posix":
            repo_root = Path(__file__).resolve().parents[2]
            order_script = repo_root / "scripts" / "mac" / "order-now.sh"
            home_r = tmpdir("low-region-")
            (home_r / ".config" / "ark").mkdir(parents=True)
            (home_r / ".config" / "ark" / "push.env").write_text(
                "ARK_PHONE_TOPIC=t-reg\nARK_PHONE_PIN=9527\n", encoding="utf-8",
            )
            curl_log = home_r / "curl.args"
            fake_bin = home_r / "bin"
            fake_bin.mkdir()
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{curl_log}'\nprintf 200\n",
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            env_r = {
                **os.environ,
                "HOME": str(home_r),
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "COS_REGION": "ap-beijing",
                "ARK_ACTION_LOG": "/dev/null",
                "MAC_PY": sys.executable,
            }
            env_r.pop("ARK_CMD_COS_BASE", None)
            res_reg = subprocess.run(
                ["bash", str(order_script), "--no-abort", '{"action":"tacet_shots","on":false}'],
                capture_output=True, text=True, env=env_r, timeout=20,
            )
            logged = curl_log.read_text(encoding="utf-8") if curl_log.exists() else ""
            check("order-now.sh 支持 COS_REGION 环境变量覆盖地域",
                  (res_reg.returncode, ".cos.ap-beijing.myqcloud.com/cmd/" in logged),
                  (0, True))
    finally:
        phone.COS_ONLINE_SWEEP_SEC = saved_sweep
        phone.urllib = saved_urllib


def _part_wire_audit_final_race_and_hazards():  # noqa: C901
    """终审硬伤与中低隐患回归：唯一原子 claim+order 闸门、串行 COS 巡检锁、持久化防乱序账、严格 409 覆盖冲突码、错 PIN 单条汇总、NaN/Inf 拒收、垃圾优先级与纯人话门禁。"""
    import ast
    import base64
    import gzip
    import http.server
    import json
    import logging
    import os
    import subprocess
    import threading
    import time
    import types
    import urllib.error
    import urllib.request

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                "win32con", "win32file", "servicemanager", "win32process",
                "win32security", "win32ts", "win32profile", "wmi", "pythoncom",
                "win32com", "win32com.client")

    from ark_relay.core import texts
    from ark_relay.features import phone
    from ark_relay.features.phone_parts import channel, wire

    PIN = "9527"
    NOW = int(time.time())

    class _RaceCos:
        def __init__(self, del_delay: float = 0.0):
            self.o: dict[str, bytes] = {}
            self.dels: list[str] = []
            self.on_list = None
            self.on_get = None
            self.del_delay = del_delay
            self._lock = threading.Lock()
            self.concurrent_list = 0
            self._in_list = 0

        def list_objects(self, prefix: str = "", **kw) -> list[str]:
            with self._lock:
                self._in_list += 1
                self.concurrent_list = max(self.concurrent_list, self._in_list)
            try:
                if self.on_list:
                    hook, self.on_list = self.on_list, None
                    hook()
                with self._lock:
                    return sorted(k for k in self.o if k.startswith(prefix))
            finally:
                with self._lock:
                    self._in_list -= 1

        def get_object(self, key: str, **kw) -> "bytes | None":
            if self.on_get:
                self.on_get(key)
            with self._lock:
                val = self.o.get(key)
            return val.encode("utf-8") if isinstance(val, str) else val

        def delete_object(self, key: str, **kw) -> bool:
            if self.del_delay > 0:
                time.sleep(self.del_delay)
            with self._lock:
                self.dels.append(key)
                self.o.pop(key, None)
            return True

    def _env(ts: int, cid: str, body: dict, pin: str = PIN) -> str:
        return json.dumps(
            {"v": 1, "kind": "cmd", "pin": pin, "ts": ts, "cmd_id": cid, "body": body},
            ensure_ascii=False, separators=(",", ":"),
        )

    def _line(mid: str, ts: int, raw: str) -> str:
        return json.dumps({"id": mid, "time": ts, "event": "message", "message": raw}, ensure_ascii=False)

    def _master(v: str, path: str = "关卡") -> dict:
        return {"action": "set_master", "confirmed": True, "game": "MAA", "path": path, "value": v}

    class _EmptyResp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    saved_urllib = phone.urllib
    try:
        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: _EmptyResp()),
            error=urllib.error,
        )

        print("[1. Blocker #3a：开机 LIST 进行中，实时 ntfy 先执行同 cmd_id → 严格只执行 1 次且清净慢 COS 副本]")
        c1 = _RaceCos()
        b1 = channel.Mailbox("t-p1", PIN, tmpdir("race-p1-"), cmd_cos=c1)
        live1: list[str] = []
        cid1 = f"{NOW * 1000}-0000bbbb"
        raw1 = _env(NOW, cid1, {"action": "run_now", "confirmed": True})

        def _hook_p1():
            t = threading.Thread(
                target=lambda: b1._handle_stream_line(_line("nB", NOW, raw1), lambda x: live1.append(x["action"])),
            )
            t.start()
            t.join(5.0)
            b1.flush_cos_cleanup(2.0)
            c1.o[f"cmd/{NOW}-{cid1}.json"] = raw1.encode("utf-8")

        c1.on_list = _hook_p1
        boot1 = [x["action"] for x in channel.boot_backlog(b1.fetch(), wire.log, started=NOW - 5)]
        b1.close()
        check("P1：实时执行 run_now 后开机不再重复交出且 COS 副本删净",
              (live1, boot1, list(c1.o)), (["run_now"], [], []))

        print("\n[2. Blocker #3b：开机补收与在线 COS 巡检并发抢同 cmd_id → 串行锁零并发且严格执行 1 次]")
        c2 = _RaceCos()
        b2 = channel.Mailbox("t-v7c", PIN, tmpdir("race-v7c-"), cmd_cos=c2)
        sweep2: list[str] = []
        cid2a = f"{(NOW - 2) * 1000}-aaaa0001"
        cid2b = f"{(NOW - 1) * 1000}-bbbb0002"
        c2.o[f"cmd/{NOW - 2}-{cid2a}.json"] = _env(NOW - 2, cid2a, {"action": "run_now", "confirmed": True}).encode("utf-8")
        c2.o[f"cmd/{NOW - 1}-{cid2b}.json"] = _env(NOW - 1, cid2b, _master("新关卡")).encode("utf-8")
        fired = [False]

        def _on_get_v7c(k: str):
            if cid2b in k and not fired[0]:
                fired[0] = True
                t = threading.Thread(target=lambda: b2._drain_cos_fallback(lambda x: sweep2.append(x["action"])))
                t.start()
                t.join(5.0)
                check("V7c 并发巡检不死锁", not t.is_alive(), True)

        c2.on_get = _on_get_v7c
        boot2 = [x["action"] for x in channel.boot_backlog(b2.fetch(), wire.log, started=NOW - 5)]
        b2.close()
        check("V7c：开机与在线巡检合并后每条指令严格只执行 1 次且零并发 LIST",
              (sorted(sweep2 + boot2), c2.concurrent_list, list(c2.o)),
              (["run_now", "set_master"], 1, []))

        print("\n[3. Blocker #2：开机积压 [X1, X2, A旧] 逐条执行期间插入实时 B新 → A旧被拦截，最终值必为 B新]")
        for defer_claim in (True, False):
            c3 = _RaceCos(del_delay=0.18)
            b3 = channel.Mailbox("t-p2", PIN, tmpdir(f"race-p2-{defer_claim}-"), cmd_cos=c3)
            b3._defer_cos_delete = True
            b3._defer_claim = defer_claim
            order3: list[tuple[str, str]] = []
            for idx, (ts_i, val_i, path_i) in enumerate([
                (NOW - 900, "X1", "甲"),
                (NOW - 800, "X2", "乙"),
                (NOW - 700, "A旧", "关卡"),
            ]):
                cid_i = f"{ts_i * 1000}-0000000{idx}"
                c3.o[f"cmd/{ts_i}-{cid_i}.json"] = _env(ts_i, cid_i, _master(val_i, path_i)).encode("utf-8")
            acc3 = b3.fetch()
            t3 = threading.Thread(
                target=lambda: b3.dispatch_backlog(
                    acc3, lambda body: order3.append((body["path"], body["value"])),
                    started=NOW - 5, log=wire.log,
                ),
            )
            t3.start()
            time.sleep(0.08)
            b3._handle_stream_line(
                _line("nBnew", NOW, _env(NOW, f"{NOW * 1000}-0000bnew", _master("B新"))),
                lambda x: order3.append((x["path"], x["value"])),
            )
            t3.join(5.0)
            b3.flush_cos_cleanup(2.0)
            b3.close()
            stage_vals = [v for p, v in order3 if p == "关卡"]
            check(f"P2(defer_claim={defer_claim})：A旧绝不覆盖 B新且 COS 全部删净",
                  (stage_vals, "A旧" in stage_vals, list(c3.o)),
                  (["B新"], False, []))

        # 3b. 真实 _start_phone_channel 接线端到端复核 P2：真实 Mailbox + 慢 COS DELETE + 并发实时 B新
        import boot_stages as _bs
        c3_e2e = _RaceCos(del_delay=0.15)
        for idx, (ts_i, val_i, path_i) in enumerate([
            (NOW - 900, "X1", "甲"),
            (NOW - 800, "X2", "乙"),
            (NOW - 700, "A旧", "关卡"),
        ]):
            cid_i = f"{ts_i * 1000}-e2e0000{idx}"
            c3_e2e.o[f"cmd/{ts_i}-{cid_i}.json"] = _env(ts_i, cid_i, _master(val_i, path_i)).encode("utf-8")
        applied_e2e: list[tuple[str, str]] = []
        done_e2e = threading.Event()
        stop_e2e = threading.Event()

        class _SilentHb:
            def __init__(self, *a, **k):
                pass

            def loop(self, stop):
                stop_e2e.wait(3.0)

            def watch(self):
                pass

            def cos_report(self):
                return {"cos": False}

        class _StreamE2E:
            status = 200

            def __iter__(self):
                yield (json.dumps({"id": "o-e2e", "time": NOW, "event": "open"}) + "\n").encode("utf-8")
                time.sleep(0.08)
                yield (_line("nB-e2e", NOW, _env(NOW, f"{NOW * 1000}-e2e0bnew", _master("B新"))) + "\n").encode("utf-8")
                stop_e2e.wait(3.0)

            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def close(self):
                stop_e2e.set()

        saved_e2e = (phone.diag_cos, phone.Heartbeat, phone.state_payload, _bs.ensure_automas,
                     phone._make_phone_cmd, phone.win32event)
        phone.diag_cos = lambda _cfg: c3_e2e
        phone.Heartbeat = _SilentHb
        phone.state_payload = lambda _c, _d: {"at": NOW}
        _bs.ensure_automas = lambda *a, **k: True
        phone.win32event = types.SimpleNamespace(
            WAIT_OBJECT_0=0,
            WaitForSingleObject=lambda _ev, _ms: 0 if stop_e2e.is_set() else 258,
        )

        def _fake_make_cmd(*a, **k):
            def _run(body):
                applied_e2e.append((str(body.get("path") or ""), str(body.get("value") or "")))
                if len(c3_e2e.dels) >= 2 and any(v == "B新" for _, v in applied_e2e):
                    done_e2e.set()
            _run.drain = lambda: 0
            return _run

        phone._make_phone_cmd = _fake_make_cmd
        phone.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: _StreamE2E()),
            error=urllib.error,
        )
        svc_e2e = types.SimpleNamespace(stop_event=None)
        try:
            sd3_e2e = tmpdir("race-p2-e2e-")
            cfg3_e2e = types.SimpleNamespace(
                phone_topic="t-p2-e2e", phone_pin=PIN, state_dir=sd3_e2e,
                cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="",
            )
            phone._start_phone_channel(
                svc_e2e, cfg3_e2e,
                types.SimpleNamespace(scripts_running=lambda: False),
                types.SimpleNamespace(send=lambda *a, **k: []),
                logging.getLogger("ark.test_phone"),
            )
            deadline_e2e = time.monotonic() + 4.0
            while time.monotonic() < deadline_e2e and (len(c3_e2e.o) > 0 or not any(v == "B新" for _, v in applied_e2e)):
                time.sleep(0.02)
            time.sleep(0.1)
        finally:
            stop_e2e.set()
            if hasattr(svc_e2e, "_mailbox"):
                svc_e2e._mailbox.flush_cos_cleanup(2.0)
                svc_e2e._mailbox.close()
            (phone.diag_cos, phone.Heartbeat, phone.state_payload, _bs.ensure_automas,
             phone._make_phone_cmd, phone.win32event) = saved_e2e
            phone.urllib = types.SimpleNamespace(
                request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: _EmptyResp()),
                error=urllib.error,
            )
        stage_e2e = [v for p, v in applied_e2e if p == "关卡"]
        check("P2(_start_phone_channel 真实接线)：A旧被拦、最终关卡为 B新、COS 清净",
              (stage_e2e, "A旧" in stage_e2e, list(c3_e2e.o)),
              (["B新"], False, []))

        print("\n[4. Problem 5 & claim_for_exec：防乱序账持久化到 state.json，重启后仅 COS 旧指令 A旧仍被拦截]")
        c4 = _RaceCos()
        sd4 = tmpdir("race-p3-")
        b4_first = channel.Mailbox("t-p3", PIN, sd4, cmd_cos=c4)
        fin4: dict[str, str] = {}
        cid_a4 = f"{(NOW - 20) * 1000}-0000a0ld"
        c4.o[f"cmd/{NOW - 20}-{cid_a4}.json"] = _env(NOW - 20, cid_a4, _master("A旧")).encode("utf-8")
        b4_first._handle_stream_line(
            _line("nB", NOW - 5, _env(NOW - 5, f"{(NOW - 5) * 1000}-0000b2ew", _master("B新"))),
            lambda x: fin4.update(v=x["value"]),
        )
        b4_first.flush_cos_cleanup(2.0)
        b4_first.close()
        b4_reboot = channel.Mailbox("t-p3", PIN, sd4, cmd_cos=c4)
        for x in channel.boot_backlog(b4_reboot.fetch(), wire.log, NOW):
            fin4["v"] = x["value"]
        # 验证 claim_for_exec 直接原子闸门：同 cmd_id 仅首次 True，旧序 False
        probe_new = {"action": "set_master", "confirmed": True, "game": "MAA", "path": "关卡", "value": "C最新",
                     "_meta": {"sent": NOW, "cmd_id": f"{NOW * 1000}-cccccccc"}}
        probe_old = {"action": "set_master", "confirmed": True, "game": "MAA", "path": "关卡", "value": "D更旧",
                     "_meta": {"sent": NOW - 50, "cmd_id": f"{(NOW - 50) * 1000}-dddddddd"}}
        check("P3：重启后最终关卡仍为 B新且旧 COS 副本被删净", (fin4.get("v"), list(c4.o)), ("B新", []))
        check("claim_for_exec：首次认领 True、同 cmd_id 二次 False、严格更旧 False",
              (b4_reboot.claim_for_exec(probe_new),
               b4_reboot.claim_for_exec(probe_new),
               b4_reboot.claim_for_exec(probe_old)),
              (True, False, False))
        b4_reboot.close()

        print("\n[5. Hazard #4 & #7：50 个匿名错 PIN COS 对象 → 最多 1 条纯中文汇总 WARNING 且 texts.plain() == []]")
        recs5: list[str] = []

        class _WarnCap(logging.Handler):
            def emit(self, record):
                if record.levelno >= logging.WARNING:
                    recs5.append(record.getMessage())

        wh5 = _WarnCap(logging.WARNING)
        wire.log.addHandler(wh5)
        try:
            c5 = _RaceCos()
            for i in range(50):
                c5.o[f"cmd/{NOW}-spam{i:03d}.json"] = _env(
                    NOW, f"s{i}", {"action": "skip_shutdown"}, pin=f"guess{i}",
                ).encode("utf-8")
            out5, _, err5 = wire.fetch_cos_cmds(c5, PIN, set(), now=NOW, auto_delete=False)
        finally:
            wire.log.removeHandler(wh5)
        check("P4：50 个错 PIN 对象全部删净且只产生 1 条纯中文汇总 WARNING",
              (err5, out5, len(c5.o), len(recs5), texts.plain(recs5[0]) if recs5 else ["missing"]),
              ("", [], 0, 1, []))

        print("\n[6. Hazard #6：pack / pack_chunks / unpack / stale_cmd / fetch_cos_cmds 严拒 NaN 与 ±Infinity]")
        pack_rejected = []
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            for gz_flag in (False, True):
                try:
                    wire.pack(PIN, {"x": bad_val}, gz=gz_flag)
                    pack_rejected.append(False)
                except ValueError:
                    pack_rejected.append(True)
        chunks_rejected = False
        try:
            wire.pack_chunks(PIN, {"x": float("nan")}, "state", 200)
        except ValueError:
            chunks_rejected = True
        raw_nan = '{"v":1,"kind":"cmd","pin":"9527","ts":' + str(NOW) + ',"body":{"action":"x","v":[[{"a":NaN}],Infinity]}}'
        gz_nan = base64.b64encode(gzip.compress(b'{"action":"x","v":-Infinity}')).decode("ascii")
        raw_gz_nan = json.dumps({"v": 1, "kind": "cmd", "pin": PIN, "ts": NOW, "gz": gz_nan})
        c6 = _RaceCos()
        c6.o[f"cmd/{NOW}-nan00001.json"] = raw_nan.encode("utf-8")
        c6.o[f"cmd/{NOW}-nan00002.json"] = raw_gz_nan.encode("utf-8")
        out6, _, _ = wire.fetch_cos_cmds(c6, PIN, set(), now=NOW)
        check("pack / pack_chunks 全拒绝 NaN/±Inf", (all(pack_rejected), len(pack_rejected), chunks_rejected), (True, 6, True))
        check("unpack / stale_cmd / fetch_cos_cmds 全拒绝并清理 NaN/±Inf（含深层嵌套与 gz）",
              (wire.unpack(PIN, raw_nan, now=NOW),
               wire.unpack(PIN, raw_gz_nan, now=NOW),
               wire.stale_cmd(PIN, raw_nan, now=NOW + 999999),
               out6, list(c6.o)),
              (None, None, False, [], []))

        print("\n[7. Hazard #9：300 个低字典序匿名垃圾键不饿死真实指令（首轮命中真指令并推进垃圾清理）]")
        c7 = _RaceCos()
        for i in range(300):
            c7.o[f"cmd/0000-junk-{i:04d}.json"] = b"{bad"
        real_cid7 = f"{NOW * 1000}-abcdef01"
        c7.o[f"cmd/{NOW}-{real_cid7}.json"] = _env(NOW, real_cid7, {"action": "skip_shutdown", "on": True}).encode("utf-8")
        orig_get7 = c7.get_object

        def _slow_get7(k, **kw):
            time.sleep(0.002)
            return orig_get7(k, **kw)

        c7.get_object = _slow_get7
        out7, _, _ = wire.fetch_cos_cmds(c7, PIN, set(), now=NOW, max_sec=0.04)
        check("V12：首轮即拾取真实指令，同时在剩余预算内推进清理匿名垃圾",
              ([x["action"] for x in out7], len(c7.o) < 300), (["skip_shutdown"], True))

        print("\n[8. Blocker #1 & Hazard #6：order-now.sh 严格校验 COS 409 覆盖冲突码并拒发 NaN/Inf]")
        if os.name == "posix":
            repo_root = Path(__file__).resolve().parents[2]
            order_script = repo_root / "scripts" / "mac" / "order-now.sh"
            hits: list[str] = []
            case_resp = {"POST": (429, b'{"code":42908}'), "PUT": (409, b"")}

            class _H409(http.server.BaseHTTPRequestHandler):
                def _go(self):
                    n = int(self.headers.get("Content-Length") or 0)
                    _ = self.rfile.read(n)
                    hits.append(self.command)
                    code, body = case_resp[self.command]
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self):
                    self._go()

                def do_PUT(self):
                    self._go()

                def log_message(self, fmt, *a):
                    pass

            srv8 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H409)
            threading.Thread(target=srv8.serve_forever, daemon=True).start()
            try:
                home8 = tmpdir("ordernow-409-")
                (home8 / ".config" / "ark").mkdir(parents=True)
                (home8 / ".config" / "ark" / "push.env").write_text(
                    "ARK_PHONE_TOPIC=t-409\nARK_PHONE_PIN=9527\n", encoding="utf-8",
                )
                base8 = f"http://127.0.0.1:{srv8.server_address[1]}"
                env8 = {
                    **os.environ,
                    "HOME": str(home8),
                    "ARK_NTFY_BASE": base8,
                    "ARK_CMD_COS_BASE": base8,
                    "ARK_ACTION_LOG": "/dev/null",
                    "MAC_PY": sys.executable,
                }
                good_payload = json.dumps({"action": "tacet_shots", "on": False})
                for label, body_409, want_ok in (
                    ("XML FileAlreadyExists", b"<Error><Code>FileAlreadyExists</Code></Error>", True),
                    ("XML 带空白 ObjectAlreadyExists", b"<Error><Code> ObjectAlreadyExists </Code></Error>", True),
                    ("JSON KeyAlreadyExists", b'{"Code":"KeyAlreadyExists"}', True),
                    ("JSON ForbidOverwrite", b'{"code":"ForbidOverwrite"}', True),
                    ("XML OperationAborted（拒）", b"<Error><Code>OperationAborted</Code></Error>", False),
                    ("PathConflict 嵌套 FileAlreadyExists（拒）", b"<Error><Code>PathConflict</Code><Message>FileAlreadyExists</Message></Error>", False),
                    ("小写 <code>FileAlreadyExists</code>（拒）", b"<Error><code>FileAlreadyExists</code></Error>", False),
                    ("代理 HTML 页（拒）", b"<html><body>409 Conflict</body></html>", False),
                    ("空响应体（拒）", b"", False),
                ):
                    case_resp["PUT"] = (409, body_409)
                    res8 = subprocess.run(
                        ["bash", str(order_script), "--no-abort", good_payload],
                        capture_output=True, text=True, env=env8, timeout=20,
                    )
                    check(f"order-now.sh 409 判定：{label}", res8.returncode == 0, want_ok)
                # NaN / Infinity 必须在发包前拒绝（0 次网络请求）
                hits.clear()
                res_nan = subprocess.run(
                    ["bash", str(order_script), "--no-abort", '{"action":"tacet_shots","on":false,"x":[NaN,Infinity]}'],
                    capture_output=True, text=True, env=env8, timeout=20,
                )
                check("order-now.sh 拒绝 NaN/Infinity 且 0 次发包",
                      (res_nan.returncode != 0, hits), (True, []))
            finally:
                srv8.shutdown()
                srv8.server_close()

        print("\n[9. Hazard #7：核验 wt-d2 新增的全部 WARNING/ERROR/exception 文案均过 texts.plain() == []]")
        relay_root = Path(__file__).resolve().parents[1]
        checked_msgs = [
            "开机补收手机离线积压指令没成功，实时通道照常运行",
            "手机指令的新旧顺序记录写不进状态文件，重启后旧指令会盖回新设置",
            "从腾讯云补收离线指令没成功，稍后再试",
            "云端离线指令补收没成功，等待下一轮再试",
            "云端补收的手机指令执行没成功，通道继续运行",
            "开机补收云端离线指令没成功，稍后在通道重连时再试",
            "补读到的手机指令执行没成功，通道继续运行",
            "手机指令执行没成功，通道继续运行",
            "开机积压的手机指令执行没成功，通道继续运行",
            "云端离线指令解压失败，已丢弃并清理",
            "云端补收发现 50 条口令不对的离线指令，已忽略并清理",
            "手机信箱每日计数账本读不出来，按空重新计数",
            "手机信箱每日计数账本写不进去，本次用量未记账",
            "待办文件没配腾讯云存储，也未开启海外备用开关，本次不拉取",
        ]
        bad_plain = [(m, texts.plain(m)) for m in checked_msgs if texts.plain(m)]
        # 同时确认源码里确实包含这些已整改的纯中文告警且不含已废旧串
        src_joined = "\n".join(
            (relay_root / rel).read_text(encoding="utf-8")
            for rel in (
                "ark_relay/features/phone.py",
                "ark_relay/features/phone_parts/channel.py",
                "ark_relay/features/phone_parts/wire.py",
                "ark_relay/features/phone_parts/inbox.py",
            )
        )
        old_bad_gone = all(
            old not in src_joined
            for old in (
                "实时监听照常运行",
                "COS 离线指令解压失败",
                "的 PIN 不匹配，拒绝执行并立即清理",
            )
        )
        # 抽检新改的 phone.py:307 对应 AST 节点不再含旧模糊词/术语
        phone_tree = ast.parse((relay_root / "ark_relay/features/phone.py").read_text(encoding="utf-8"))
        boot_exc_ok = any(
            isinstance(n, ast.Constant) and n.value == "开机补收手机离线积压指令没成功，实时通道照常运行"
            for n in ast.walk(phone_tree)
        )
        check("全部 wt-d2 新增告警均过 texts.plain() == [] 且旧不合格串已清零",
              (bad_plain, old_bad_gone, boot_exc_ok), ([], True, True))
    finally:
        phone.urllib = saved_urllib


def _part_d2_signoff_fixes():
    """终审 3 项整改实测：msgspec 拒 1e400 溢出全链路、OrderLedger 远未来防毒化与容错、order-now.sh ElementTree 顶层 409 与中文拒发。"""
    import base64
    import gzip
    import json
    import logging
    import os
    import time
    import types
    import urllib.error
    import urllib.request

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ark_relay.core import statestore as ss, texts
    from ark_relay.features.phone_parts import channel, order_ledger, wire

    PIN = "9527"
    NOW = int(time.time())

    class _Empty:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _MemCos:
        def __init__(self):
            self.o: dict[str, bytes] = {}

        def list_objects(self, prefix, timeout=8):
            return [k for k in self.o if k.startswith(prefix)]

        def get_object(self, key, timeout=8):
            return self.o.get(key)

        def delete_object(self, key, timeout=8):
            self.o.pop(key, None)

    def _env(ts, cid, body):
        return json.dumps({"v": 1, "kind": "cmd", "pin": PIN, "ts": ts, "cmd_id": cid, "body": body}, ensure_ascii=False)

    def _line(mid, ts, raw):
        return json.dumps({"id": mid, "time": ts, "event": "message", "message": raw})

    def _master(v):
        return {"action": "set_master", "confirmed": True, "game": "MAA", "path": "关卡", "value": v}

    def _wrap_deep(tok, depth):
        s = tok
        for i in range(depth):
            s = f"[{s}]" if i % 2 == 0 else f'{{"k":{s}}}'
        return s

    saved_urllib = channel.urllib
    channel.urllib = types.SimpleNamespace(
        request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: _Empty()),
        error=urllib.error,
    )
    try:
        print("[1. Finding #1：msgspec.json.decode + 全深度有限数守卫拒 1e400 / -1e400 / 1E999 / NaN / ±Inf]")
        raw_q1 = (
            '{"v":1,"kind":"cmd","pin":"9527","ts":' + str(NOW)
            + ',"cmd_id":"' + str(NOW * 1000) + '-0000dddd","body":{"action":"set_master","confirmed":true,'
            + '"game":"MAA","path":"x","value":[[{"a":1e400}],-1e400]}}'
        )
        check("unpack 拒嵌套 1e400/-1e400", wire.unpack(PIN, raw_q1, now=NOW), None)
        sd1 = tmpdir("signoff-f1-")
        all_rejected = True
        for tok in ("1e400", "-1e400", "1E999", "NaN", "Infinity", "-Infinity"):
            deep = _wrap_deep(tok, 50)
            raw_d = (
                f'{{"v":1,"kind":"cmd","pin":"{PIN}","ts":{NOW},"cmd_id":"{NOW * 1000}-bad00001",'
                f'"body":{{"action":"set_master","confirmed":true,"game":"MAA","path":"x","value":{deep}}}}}'
            )
            gz_b = base64.b64encode(gzip.compress(f'{{"action":"set_master","value":{deep}}}'.encode())).decode("ascii")
            raw_gz = json.dumps({"v": 1, "kind": "cmd", "pin": PIN, "ts": NOW, "gz": gz_b})
            cos1 = _MemCos()
            cos1.o[f"cmd/{NOW}-f1a.json"] = raw_d.encode("utf-8")
            cos1.o[f"cmd/{NOW}-f1b.json"] = raw_gz.encode("utf-8")
            out_c, _, _ = wire.fetch_cos_cmds(cos1, PIN, set(), now=NOW)
            ran1: list[dict] = []
            b1 = channel.Mailbox("t-f1", PIN, sd1)
            b1._handle_stream_line(_line(f"m-{tok}", NOW, raw_d), ran1.append)
            b1.close()
            if (wire.unpack(PIN, raw_d, now=NOW) is not None
                    or wire.unpack(PIN, raw_gz, now=NOW) is not None
                    or wire.stale_cmd(PIN, raw_d, now=NOW + 999999)
                    or out_c or cos1.o or ran1):
                all_rejected = False
        check("unpack / gz / stale_cmd / COS / 实时流全链路严拒 50 层 1e400/-1e400/1E999/NaN/±Inf", all_rejected, True)

        print("\n[2. Finding #2：OrderLedger 异常落盘容错 + +20h 偏快时钟不毒化 phone_order + 纯中文告警]")
        ledger = order_ledger.OrderLedger(keep=256, now_ms=lambda: NOW * 1000)
        loaded = ledger.load_dict({
            "set_master|MAA:好": NOW * 1000,
            "set_master|MAA:远未来": (NOW + 20 * 3600) * 1000,
            "set_master|MAA:负数": -10,
            "set_master|MAA:零": 0,
            "set_master|MAA:布尔": True,
            "set_master|MAA:浮点": 1.5,
            "set_master|MAA:字串": "123",
            "no_pipe": NOW * 1000,
            "|empty": NOW * 1000,
        })
        check("OrderLedger.load_dict 仅保留合法有限正整数且 <= now+5m", loaded, {("set_master", "MAA:好"): NOW * 1000})
        check("OrderLedger.sanitize_ts 拒远未来返回 None",
              (ledger.sanitize_ts((NOW + 3600) * 1000, warn=False), ledger.sanitize_ts(NOW * 1000, warn=False)),
              (None, NOW * 1000))

        # V2a：6 种异常 state.json 均不阻拦正常指令，且写盘自动洗净
        v2a_ok = True
        for tag, bad_val in (
            ("list", [1, 2]),
            ("str", "corrupt"),
            ("mixed", {"set_master|MAA:关卡": "123", "bad": NOW * 1000, "|x": NOW * 1000, "set_master|MAA:b": True}),
            ("neg", {"set_master|MAA:关卡": -500}),
            ("zero", {"set_master|MAA:关卡": 0}),
            ("future", {"set_master|MAA:关卡": (NOW + 20 * 3600) * 1000}),
        ):
            sd_a = tmpdir(f"signoff-v2a-{tag}-")
            ss.StateStore(sd_a).set("queues", "phone_order", bad_val)
            got_a: list[str] = []
            ba = channel.Mailbox("t-v2a", PIN, sd_a)
            ba._handle_stream_line(_line("nA", NOW, _env(NOW, f"{NOW * 1000}-a0a00001", _master("正常新值"))),
                                   lambda x: got_a.append(x["value"]))
            ba.close()
            if got_a != ["正常新值"] or ss.StateStore(sd_a).get("queues", "phone_order") != {"set_master|MAA:关卡": NOW * 1000}:
                v2a_ok = False
        check("V2a：6 种异常/远未来 phone_order 落盘均不拦正常指令且自动洗净", v2a_ok, True)

        # V2b：+20h 偏快时钟指令告警 1 次纯中文，不毒化 phone_order，后续正常与重启后指令照常执行，旧指令仍被拦
        sd_b = tmpdir("signoff-v2b-")
        warns_b: list[str] = []

        class _WCap(logging.Handler):
            def emit(self, rec):
                if rec.levelno >= logging.WARNING:
                    warns_b.append(rec.getMessage())

        wh_b = _WCap(logging.WARNING)
        order_ledger.log.addHandler(wh_b)
        try:
            got_b: list[str] = []
            fut = NOW + 20 * 3600
            b_f = channel.Mailbox("t-v2b", PIN, sd_b)
            b_f._handle_stream_line(_line("nF", fut, _env(fut, f"{fut * 1000}-f0f09999", _master("时钟快20小时"))),
                                    lambda x: got_b.append(x["value"]))
            b_f._handle_stream_line(_line("nN", NOW, _env(NOW, f"{NOW * 1000}-n0n09999", _master("正常新值"))),
                                    lambda x: got_b.append(x["value"]))
            b_f.close()
            b_re = channel.Mailbox("t-v2b", PIN, sd_b)
            b_re._handle_stream_line(_line("nN2", NOW + 1, _env(NOW + 1, f"{(NOW + 1) * 1000}-n2n29999", _master("重启后新值"))),
                                     lambda x: got_b.append(x["value"]))
            b_re._handle_stream_line(_line("nOld", NOW - 60, _env(NOW - 60, f"{(NOW - 60) * 1000}-o0o09999", _master("更旧值"))),
                                     lambda x: got_b.append(x["value"]))
            b_re.close()
        finally:
            order_ledger.log.removeHandler(wh_b)
        saved_b = ss.StateStore(sd_b).get("queues", "phone_order")
        check("V2b：+20h 偏快不锁死后续/重启后正常指令且旧指令仍被拦",
              (got_b, saved_b, len(warns_b), texts.plain(warns_b[0]) if warns_b else ["missing"]),
              (["时钟快20小时", "正常新值", "重启后新值"], {"set_master|MAA:关卡": (NOW + 1) * 1000}, 1, []))

        print("\n[3. Finding #3：order-now.sh ElementTree 顶层 <Error>/<Code> 校验与 1e400 纯中文无栈拒发]")
        if os.name == "posix":
            _verify_signoff_order_now(_wrap_deep, texts)
    finally:
        channel.urllib = saved_urllib


def _verify_signoff_order_now(wrap_deep, texts):
    """核验 order-now.sh 使用 ElementTree 仅认顶层 <Error>/<Code> 且以纯中文无栈拒发 1e400/NaN/Inf。"""
    import http.server
    import json
    import os
    import subprocess
    import threading

    order_script = Path(__file__).resolve().parents[2] / "scripts" / "mac" / "order-now.sh"
    case_resp = {"POST": (429, b'{"code":42908}'), "PUT": (409, b"")}
    hits3: list[str] = []

    class _H3(http.server.BaseHTTPRequestHandler):
        def _go(self):
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits3.append(self.command)
            code, body = case_resp[self.command]
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self._go()

        def do_PUT(self):
            self._go()

        def log_message(self, fmt, *a):
            pass

    srv3 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H3)
    threading.Thread(target=srv3.serve_forever, daemon=True).start()
    try:
        home3 = tmpdir("signoff-f3-")
        (home3 / ".config" / "ark").mkdir(parents=True)
        (home3 / ".config" / "ark" / "push.env").write_text(
            "ARK_PHONE_TOPIC=t-f3\nARK_PHONE_PIN=9527\n", encoding="utf-8",
        )
        base3 = f"http://127.0.0.1:{srv3.server_address[1]}"
        env3 = {
            **os.environ, "HOME": str(home3),
            "ARK_NTFY_BASE": base3, "ARK_CMD_COS_BASE": base3,
            "ARK_ACTION_LOG": "/dev/null", "MAC_PY": sys.executable,
        }
        good3 = json.dumps({"action": "tacet_shots", "on": False})
        for name3, body3, want3 in (
            ("内嵌假码在前顶层 OperationAborted 在后（Message）",
             b"<Error><Message><Code>FileAlreadyExists</Code></Message><Code>OperationAborted</Code></Error>", False),
            ("内嵌假码在前顶层 OperationAborted 在后（Nested）",
             b"<Error><Nested><Code>FileAlreadyExists</Code></Nested><Code>OperationAborted</Code></Error>", False),
            ("双顶层 Code 冲突",
             b"<Error><Code>FileAlreadyExists</Code><Code>OperationAborted</Code></Error>", False),
            ("XML 注释假码在前",
             b"<Error><!-- <Code>FileAlreadyExists</Code> --><Code>OperationAborted</Code></Error>", False),
            ("命名空间前缀拒收",
             b'<Error xmlns="http://cos.myqcloud.com"><Code>FileAlreadyExists</Code></Error>', False),
            ("UTF-8 BOM 真冲突 XML",
             b"\xef\xbb\xbf<Error><Code>\n  FileAlreadyExists \n</Code></Error>", True),
            ("UTF-8 BOM JSON 数字 code + 字符串 Code",
             b'\xef\xbb\xbf{"code":409,"Code":"KeyAlreadyExists"}', True),
            ("1MB 填充后顶层真冲突",
             b"<Error><Message>" + b"x" * (1024 * 1024) + b"</Message><Code>FileAlreadyExists</Code></Error>", True),
        ):
            case_resp["PUT"] = (409, body3)
            r3 = subprocess.run(["bash", str(order_script), "--no-abort", good3],
                                capture_output=True, text=True, env=env3, timeout=20)
            check(f"order-now.sh 顶层 409：{name3}", r3.returncode == 0, want3)
        for tok3 in ("1e400", "-1e400", "1E999", "NaN", "Infinity"):
            hits3.clear()
            bad_p = f'{{"action":"tacet_shots","on":false,"x":{wrap_deep(tok3, 40)}}}'
            r_bad = subprocess.run(["bash", str(order_script), "--no-abort", bad_p],
                                   capture_output=True, text=True, env=env3, timeout=20)
            err_txt = (r_bad.stdout + r_bad.stderr).strip()
            check(f"order-now.sh 拒 {tok3}：0 外发、纯中文、无 Python 栈",
                  (r_bad.returncode != 0, hits3, "Traceback" in err_txt, texts.plain(err_txt.lstrip("✗ "))),
                  (True, [], False, []))
    finally:
        srv3.shutdown()
        srv3.server_close()


if __name__ == "__main__":
    sys.exit(run_parts([_part_phone_main, _part_phone_channel_boot, _part_phone_cmd_gate, _part_phone_cmd_queue, _part_phone_drained_failure_pushed, _part_phone_gzip, _part_phone_order_failed_pushed, _part_phone_quiet, _part_phone_receipts, _part_phone_sent, _part_phone_silent, _part_phone_stale_cmd, _part_phone_state, _part_phone_state_cos, _part_receipt_target, _part_channel_down, _part_cli_commands, _part_cmd_test_channels, _part_command_table, _part_commands_gates, _part_mailbox_close_windows, _part_payload_roundtrip, _part_test_windows, _part_heartbeat_main, _part_heartbeat_cos, _part_resources, _part_snapshot, _part_inbox_poll, _part_monthcard_concurrency_and_io, _part_state_pusher_concurrency, _part_stage_paths_v57_and_estop_kill, _part_snapshot_runtime_csv, _part_blocker02_cos_cmd_and_dual_write, _part_wire_audit_h1_m1_m2_m3_low, _part_wire_audit_final_race_and_hazards, _part_d2_signoff_fixes]))
