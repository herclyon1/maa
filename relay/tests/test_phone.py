"""Phone remote state, commands, heartbeat, resources, runtime snapshot, and inbox polling."""
from __future__ import annotations

# ruff: noqa: E402, PLC0415
import argparse, base64, contextlib, gzip, hashlib, inspect, io, json, logging, os, random, re
import shutil, sys, threading, time, types, urllib.error, urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fx_dir, mas_queue, mas_script, run_parts, tmpdir, write_mas_yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _fakes import FakeHb, Log, Notes3, Notes6 as _Notes, Pushes, _FakeInboxCos, _Notifier, _Resp2 as _R2, _stub_win32

_SVC = ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
        "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")
_COM, PIN, TOPIC = ("win32com", "win32com.client"), "8964", "topic-abc"


class _Eng:
    def __init__(self, busy): self.busy = busy
    def scripts_running(self): return self.busy


class _Resp:
    def __init__(self, body: bytes = b"", status: int = 200): self.status, self._body, self.closed = status, body, False
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def __iter__(self): return iter(io.BytesIO(self._body))
    def read(self): return self._body
    def close(self): self.closed = True


class _Net:
    def __init__(self, *answers):
        self.sent: list[tuple[str, str, bytes, dict]] = []; self.queue, self.fail = list(answers), None
    def urlopen(self, req, timeout=None):
        self.sent.append((req.full_url, req.get_method(), req.data or b"", {k.lower(): v for k, v in req.header_items()}))
        if self.fail is not None: raise self.fail
        nxt = self.queue.pop(0) if self.queue else _Resp()
        if isinstance(nxt, BaseException): raise nxt
        return nxt
    def methods(self): return [m for _, m, _, _ in self.sent]
    def posts(self): return [(u, b) for u, m, b, _ in self.sent if m == "POST"]


def _use_net(net):
    from ark_relay.features import phone
    phone.urllib = types.SimpleNamespace(request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=net.urlopen), error=urllib.error)
    return phone.urllib


def _with_net(net, fn):
    from ark_relay.features import phone
    saved = phone.urllib; _use_net(net)
    try: return fn()
    finally: phone.urllib = saved


class _Logs(logging.Handler):
    def __init__(self, level=logging.NOTSET): super().__init__(level); self.recs: list[tuple[int, str]] = []
    def emit(self, record): self.recs.append((record.levelno, record.getMessage()))
    def lines(self, level=logging.NOTSET): return [m for lv, m in self.recs if lv >= level]
    def warnings(self): return self.lines(logging.WARNING)
    def infos(self, word=""): return [m for lv, m in self.recs if lv == logging.INFO and word in m]
    def clear(self): self.recs.clear()


def _hook(logger, handler, level=logging.DEBUG, propagate=None):
    logger.addHandler(handler); logger.setLevel(level)
    if propagate is not None: logger.propagate = propagate
    return handler


def _raises(fn) -> bool:
    try: fn()
    except Exception:  # noqa: BLE001
        return True
    return False


def _bare(bodies): return [{k: v for k, v in b.items() if k != "_meta"} for b in bodies]
def _ntfy_lines(*ev): return ("\n".join(json.dumps(e, ensure_ascii=False) for e in ev) + "\n").encode("utf-8")
def _ntfy_err(http: int, code: int = 0, text: str = "", headers=None):
    return urllib.error.HTTPError("https://ntfy.sh/x", http, "err", headers or {},
                                  io.BytesIO(json.dumps({"code": code, "http": http, "error": text}).encode() if code else b""))
def _order(action, mid, sent=None, **kw):
    now = int(time.time())
    return {"action": action, "confirmed": True, **kw,
            "_meta": {"sent": now if sent is None else sent, "ntfy_time": now, "ntfy_id": mid, "via": "live"}}
def _proc(pid, name):
    from ark_relay.core import winproc
    return winproc.ProcInfo(pid=pid, name=name, exe="", cmdline=(), create_time=1.0)


@contextlib.contextmanager
def _patched(*patches):
    with contextlib.ExitStack() as stack:
        for mod, name, value in patches: stack.enter_context(mock.patch.object(mod, name, value))
        yield


def _task_create_in_problems(body) -> list:
    if not isinstance(body, dict): return ["not an object"]
    out = ([] if set(body) == {"mode", "tasks"} else [f"keys {sorted(body)}"]) + (
        [] if body.get("mode") in ("AutoProxy", "ScriptConfig", "ScriptView") else [f"mode {body.get('mode')!r}"])
    def nodes(where, given):
        if not isinstance(given, dict) or [str(k) for k in given] != [str(i) for i in range(len(given))]:
            return [f"{where}: indices {given!r}"]
        got = []
        for k, n in given.items():
            if not isinstance(n, dict) or not isinstance(n.get("uid"), str): got.append(f"{where}[{k}]: no uid"); continue
            if set(n) - {"uid", "params", "children"}: got.append(f"{where}[{k}]: keys {sorted(n)}")
            if not isinstance(n.get("params", {}), dict): got.append(f"{where}[{k}]: params")
            got += nodes(f"{where}[{k}].children", n.get("children", {}))
        return got
    tasks = body.get("tasks")
    return out + (["tasks must hold exactly one node"] if not isinstance(tasks, dict) or len(tasks) != 1 else nodes("tasks", tasks))


def _part_pack_and_payload():
    """pack/unpack, gzip, state_payload shape, and silent-failure error markers/dedup."""
    from ark_relay.core import plan
    from ark_relay.features import echofarm, modes, phone, snapshot, weeklyboss

    raw = phone.pack(PIN, {"action": "skip_shutdown"}); msg = phone.unpack(PIN, raw)
    def stamped(age): return json.dumps({**json.loads(raw), "ts": int(time.time()) - age}, ensure_ascii=False)
    bad_unpacks = [phone.unpack(p, t) for p, t in (("1234", raw), (PIN, '{"kind":"cmd","body":{}}'), (PIN, "hello"),
                                                   (PIN, "[1,2,3]"), (PIN, stamped(phone.MAX_AGE + 60)),
                                                   (PIN, json.dumps({**json.loads(raw), "ts": "刚刚"})))]
    BODY = {"options": {f"键{i}": ["候选甲", "候选乙", "候选丙"] for i in range(60)}, "plan": "明日安排" * 30, "at": 1}
    pb, gb = phone.pack(PIN, BODY, "state").encode(), phone.pack(PIN, BODY, "state", gz=True).encode()
    bad_gz = json.dumps({"v": 1, "kind": "state", "pin": PIN, "ts": int(time.time()), "gz": "非base64"})
    sm = json.loads(phone.pack(PIN, {"at": 1}, "state").encode())
    check("pack/unpack与gzip",
          ((msg and msg["body"], msg and msg["kind"]), bad_unpacks, bool(phone.unpack(PIN, stamped(11 * 3600))),
           (phone.unpack(PIN, phone.pack(PIN, {"stage": "1-7"}, kind="state")) or {}).get("kind"),
           phone.unpack(PIN, pb.decode())["body"] == BODY, phone.unpack(PIN, gb.decode())["body"] == BODY,
           len(gb) * 2 < len(pb), phone.unpack(PIN, bad_gz), phone.unpack("0000", gb.decode()), "body" in sm and "gz" not in sm),
          (({"action": "skip_shutdown"}, "cmd"), [None] * 6, True, "state", True, True, True, None, None, True))

    FULL = {"MAA": {"关卡": "1-7", "理智药": 9}, "MaaEnd": {"Stage": "藏剑谷", "MedicineNumb": 2}, "OK-WW": {"WhichToFarm": "残象聚落"},
            "ark-relay": "跑着", "程序": {"MAA.exe": True, "Endfield.exe": False, "MaaEnd.exe": True}, "OK-WW配置": {"大": "不发"}}
    FULL_RT, EMPTY_RT = (snapshot, "read_runtime", lambda: dict(FULL)), (snapshot, "read_runtime", lambda: {})
    NO_PLAN, NO_MAINT = (plan, "plan_blocks", lambda d: {"read": False, "maintenance": [], "blocks": []}), (plan, "maintenance_lines", lambda day: [])
    STATE, AUTOMAS = tmpdir(), tmpdir(); models = AUTOMAS / "app" / "models" / "config"; models.mkdir(parents=True)
    (models / "user_config.py").write_text(
        'class MaaUserConfig(DomainEntry):\n    class InfoFields(ConfigGroup):\n        RunTimesLimit: int = Field(default=3, description="失败重试上限")\n'
        '    Info: InfoFields = Field(default_factory=InfoFields)\n    class StageFields(ConfigGroup):\n'
        '        Stage: str = Field(default_factory=lambda: "AT-4", description="刷取关卡")\n        StageMode: Literal["Fixed", "Auto"] = Field(default_factory=lambda: "Fixed", description="选关模式")\n'
        '    Stage: StageFields = Field(default_factory=StageFields)\nclass OkwwUserConfig(DomainEntry):\n'
        '    class TaskFields(ConfigGroup):\n        WhichToFarm: Literal["残象聚落", "无音区"] = Field(default="", description="刷什么")\n'
        '    Task: TaskFields = Field(default_factory=TaskFields)\n', encoding="utf-8")
    write_mas_yaml(AUTOMAS,
        scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "MAA"}}, users=[("u1", {"Info": {"Name": "arknights"},
                  "Stage": {"Stage": "AT-4", "MedicineNumb": 0, "StageMode": "Fixed", "SeriesNumb": "6"},
                  "Task": {"Annihilation": "Close", "IfFight": True, "IfActivityFirst": False, "ActivityStageIndex": 2}})]),
                 mas_script("s2", "MaaEndConfig", {"Info": {"Name": "MaaEnd"}}, users=None),
                 mas_script("s3", "OkwwConfig", {"Info": {"Name": "OK-WW"}}, users=None)],
        queues=[mas_queue(f"q{i}", {"Name": nm, "TimeEnabled": True, "StartUpEnabled": False}, times=[("t0", {"Enabled": True, "Time": at})],
                          items=[(f"i{n}", {"ScriptId": sid}) for n, sid in enumerate(sids)])
                for i, (nm, (at, sids)) in enumerate({"早班": ("09:00", ["s1", "s2", "s3"]), "晚班": ("21:30", ["s1"])}.items())])
    cfg = types.SimpleNamespace(automas_dir=str(AUTOMAS), maaend_dir=str(tmpdir()), okww_dir=str(tmpdir()))
    with _patched(FULL_RT, NO_MAINT, (plan, "render_plan", lambda pb: "明天：早班 MAA/MaaEnd/OK-WW")): out = phone.state_payload(cfg, STATE)
    with _patched(EMPTY_RT, NO_MAINT): both = phone.state_payload(cfg, STATE)
    # plan_blocks：和文字版同一份，App 直接拿队列名、时刻、每个游戏，不再反解析文字
    pbk = both.get("plan_blocks") or []
    check("plan_blocks: queue, times, games, same as the text",
          ([b["queue"] for b in pbk], [[t["time"] for t in b["times"]] for b in pbk], [[g["script"] for g in b["games"]] for b in pbk],
           all(f"🕘 {t['time']}　东京 {t['tokyo']}" in both["plan"] for b in pbk for t in b["times"]),
           all(f"▸ {g['name']}" in both["plan"] for b in pbk for g in b["games"])),
          (["早班", "晚班"], [["09:00"], ["21:30"]], [["MAA", "MaaEnd", "OK-WW"], ["MAA"]], True, True))
    labels = out["options"]["_labels"]
    check("state_payload完整形状",
          (all(k in out for k in ("at", "config", "run", "queues", "relay", "options", "master", "plan")),
           isinstance(out["at"], int) and abs(out["at"] - time.time()) < 5, sorted(out["config"]), out["config"]["MAA"],
           [k for k in ("关卡链", "连战", "关卡模式") if k in out["config"]["MAA"]], [k for k in out if k in ("OK-WW配置", "程序")],
           out["run"]["服务"], sorted(out["run"]["在跑的"]), [(q["名"], q["定时"], q["脚本"]) for q in out["queues"]],
           "09:00" in both["plan"] and "21:30" in both["plan"] and [q["名"] for q in both["queues"]] == ["早班", "晚班"],
           (labels.get("MAA|Stage.Stage"), labels.get("OK-WW|Task.WhichToFarm"), "MAA|Info.RunTimesLimit" in labels),
           out["plan"].startswith("明天："), all(g in out["master"] for g in ("MAA", "MaaEnd", "OK-WW")),
           all(k in out["relay"] for k in ("调试模式", "下次别关机", "周本", "周常")), sorted(out["relay"]["周常"]),
           isinstance(out["relay"]["下次别关机"], bool)),
          (True, True, ["MAA"], {"关卡": "AT-4", "理智药": 0, "剿灭": "Close", "作战开关": True, "活动关优先": False, "活动关序号": 2},
           [], [], "跑着", ["MAA.exe", "MaaEnd.exe"], [("早班", True, ["MAA", "MaaEnd", "OK-WW"]), ("晚班", True, ["MAA"])],
           True, ("刷取关卡", "刷什么", False), True, True, True, sorted(["剿灭", "周常乐园", "周本"]), True))

    def relay(k): return phone.state_payload(cfg, STATE)["relay"][k]
    with _patched(FULL_RT, NO_PLAN):
        BY_T = {"name": "千傀重楼", "until": "2026-11-20 08:15", "started": "2026-11-20 03:30"}
        SHOWN = {"名字": "千傀重楼", "到": "2026-11-20 08:15", "从": "2026-11-20 03:30"}
        modes._store(STATE).set("modes", "debug_until", "2000-01-01 00:00"); d_exp = relay("调试模式")
        echofarm._store(STATE).set("queues", "echo_farm", BY_T); r_t = relay("刷声骸")
        echofarm._store(STATE).set("queues", "echo_farm", {**BY_T, "target_stat": "治疗效果加成", "target_set": "茜染怀想之花", "target_count": 30, "已出": 4, "总捡": 61, "未读出": 2, "参考剩余分钟": 412})
        r_s = relay("刷声骸"); echofarm._store(STATE).pop("queues", "echo_farm")
        modes._store(STATE).set("modes", "debug_until", "2999-01-01 00:00"); d_act = relay("调试模式")
    modes._store(STATE).pop("modes", "debug_until")
    check("调试与刷声骸", (d_exp, d_act, r_t, r_s),
          ("", "2999-01-01 00:00", SHOWN, {**SHOWN, "目标词条": "治疗效果加成", "目标套装": "茜染怀想之花", "目标数": 30, "已出": 4, "总捡": 61, "未读出": 2, "参考剩余分钟": 412}))

    with _patched((snapshot, "read_runtime", lambda: (_ for _ in ()).throw(ConnectionError("没开"))),
                  (plan, "plan_blocks", lambda d: (_ for _ in ()).throw(OSError("读不了")))): broken = phone.state_payload(cfg, STATE)
    nofile = types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=cfg.maaend_dir, okww_dir=cfg.okww_dir)
    with _patched(EMPTY_RT): blind = phone.state_payload(nofile, STATE)
    phone._last_error.pop("relay", None)
    with _patched((plan, "queue_rows", lambda d: (_ for _ in ()).throw(OSError("ScriptConfig 读不了"))),
                  (weeklyboss.WeeklyBossGate, "settings", lambda self: (_ for _ in ()).throw(ValueError("坏了"))), NO_MAINT):
        marked = phone.state_payload(cfg, STATE)
    check("故障降级与A3标记",
          ((broken["config"]["MAA"]["关卡"], [q["名"] for q in broken["queues"]], broken["plan"],
            all(k in broken for k in ("at", "config", "relay", "options", "master", "plan")), "下次别关机" in broken["relay"]),
           (list(blind["config"]), blind["config"]["_错误"].startswith("FileNotFoundError:"), blind["queues"]),
           marked["queues"], marked["relay"]),
          (("AT-4", ["早班", "晚班"], "", True, True), (["_错误"], True, []),
           [{"_错误": "OSError: ScriptConfig 读不了"}], {"_错误": "ValueError: 坏了"}))

    grab = _Logs(logging.DEBUG); phone.log.addHandler(grab)
    def said(w): n = sum(w in m for m in grab.warnings()); grab.clear(); return n
    def pl_empty():
        with _patched(EMPTY_RT, NO_MAINT): return phone.state_payload(cfg, STATE)
    getattr(phone, "_last_error", {}).clear()
    with mock.patch.object(modes, "debug_active", side_effect=RuntimeError("state broke")):
        st1 = pl_empty(); w1 = said("中继那一段"); pl_empty(); w2 = said("中继那一段")
    st_ok = pl_empty(); w_ok = said("中继那一段")
    with mock.patch.object(modes, "debug_active", side_effect=RuntimeError("state broke")): pl_empty(); w3 = said("中继那一段")
    getattr(phone, "_last_error", {}).clear()
    with mock.patch.object(plan, "plan_blocks", side_effect=ValueError("bad queue")):
        p1 = pl_empty().get("plan"); pw1 = said("明日安排"); pl_empty(); pw2 = said("明日安排")
    with mock.patch.object(plan, "plan_blocks", return_value={"read": True, "maintenance": [], "blocks": []}): p_ok = pl_empty().get("plan"); pw_ok = said("明日安排")
    with mock.patch.object(plan, "plan_blocks", side_effect=ValueError("bad queue")): pl_empty(); pw3 = said("明日安排")
    phone.log.removeHandler(grab)
    check("silent-audit去重复报",
          ((st1.get("relay"), w1, w2, "调试模式" in st_ok["relay"], w_ok, w3), (p1, pw1, pw2, p_ok, pw_ok, pw3)),
          (({"_错误": "RuntimeError: state broke"}, 1, 0, True, 0, 1), ("", 1, 0, "📅 明日安排", 0, 1)))


def _part_mailbox_cos_and_quota():  # noqa: C901
    """Mailbox publish/pieces/COS/fetch/stale/listen/close, Quota, StatePusher, blind gaps, day sim."""
    from ark_relay.core import notify as netretry, plan
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import phone, snapshot
    from ark_relay.features.evidence import Cos

    mb, off, net = phone.Mailbox(TOPIC, PIN, tmpdir()), phone.Mailbox("", "", tmpdir()), _Net()
    n_sm = _Net(_Resp(b"ok")); ok_sm = _with_net(n_sm, lambda: mb.publish({"at": 1, "x": "y"}))
    u, _, b, h = n_sm.sent[0]
    big = {"at": 1, "options": {"_labels": {f"MAA|Info.键{i}": f"中文标注{i}" for i in range(150)}}, "plan": "明天早班" * 40}
    n_bg = _Net(_Resp(b"ok")); ok_bg = _with_net(n_bg, lambda: mb.publish(big))
    random.seed(826); noise = "".join(random.choice("0123456789abcdef") for _ in range(20000))
    payload = {"at": 1, "plan": noise[:5000], "options": {"x": noise[5000:15000]}, "config": {"MAA": {"关卡": "AT-4"}}}
    n_pc = _Net(*[_Resp(b"ok")] * 10); _with_net(n_pc, lambda: mb.publish(payload))
    wires = [s[2] for s in n_pc.sent]; parts = [json.loads(w.decode()) for w in wires]
    blob = "".join(p["gzp"] for p in sorted(parts, key=lambda x: x["i"]))
    short = parts[:-1]; blob2 = "".join(p["gzp"] for p in sorted(short, key=lambda x: x["i"]))
    mb.RETRY_AFTER = 0; retries = []
    for ans in ([urllib.error.URLError("断")], [TimeoutError("超"), urllib.error.URLError("断")], [_Resp(b"", status=500)]):
        nr = _Net(*ans); retries.append((_with_net(nr, lambda: mb.publish({"at": 1})), len(nr.sent)))
    check("publish/压缩/切片/重试",
          ((mb.enabled, phone.Mailbox("", PIN, tmpdir()).enabled, phone.Mailbox("t", "", tmpdir()).enabled, _with_net(net, lambda: off.publish({"at": 1})), net.sent),
           (ok_sm, u, h.get("title"), "body" in json.loads(b.decode()), phone.unpack(PIN, b.decode())["body"]),
           (len(phone.pack(PIN, big, "state").encode()) > phone.Mailbox.INLINE_MAX, ok_bg, "gz" in json.loads(n_bg.sent[0][2].decode()), phone.unpack(PIN, n_bg.sent[0][2].decode())["body"] == big),
           (len(wires) > 1, max(len(w) for w in wires) <= phone.Mailbox.INLINE_MAX, len({p["sid"] for p in parts}), [p["i"] for p in parts],
            {p["n"] for p in parts}, {p["pin"] for p in parts}, json.loads(gzip.decompress(base64.b64decode(blob)).decode()) == payload,
            _raises(lambda: gzip.decompress(base64.b64decode(blob2 + "=" * (-len(blob2) % 4)))), short[0]["n"] > len(short)), retries),
          ((True, False, False, False, []), (True, f"{phone.NTFY}/{TOPIC}", "state", True, {"at": 1, "x": "y"}), (True, True, True, True),
           (True, True, 1, list(range(len(parts))), {len(parts)}, {PIN}, True, True, True), [(True, 2), (False, 2), (False, 1)]))

    # COS state
    COS, key = Cos("AKIDtest", "secret", "ark-evidence-1", "ap-shanghai"), phone.state_key(TOPIC)
    random.seed(7); BIG = {"at": 1790000000, "options": {f"k{i}": "".join(random.choice("abcdefghijk甲乙丙丁") for _ in range(40)) for i in range(400)}}
    def pub(box, body, *ans, **kw): n = _Net(*ans); return _with_net(n, lambda: box.publish(body, **kw)), n
    def no_ts(raw): d = json.loads(raw); d.pop("ts", None); return d
    cmb = phone.Mailbox(TOPIC, PIN, tmpdir(), cos=COS); t0 = int(time.time()); ok_c, nc = pub(cmb, BIG)
    url, _, put_b, put_h = nc.sent[0]; _, _, note, note_h = nc.sent[1]; np = note.decode("ascii").split(" "); back = phone.unpack(PIN, put_b.decode())
    ok_cs, ncs = pub(phone.Mailbox(TOPIC, PIN, tmpdir(), cos=COS), {"at": 1})
    sv_ns, netretry._sleep = netretry._sleep, (lambda s: None); cos_fb = []
    try:
        for errs, puts in (([urllib.error.HTTPError(f"https://{COS.host}/{key}", 403, "F", {}, io.BytesIO(b""))], 1),
                           ([urllib.error.URLError("断")] * netretry.ATTEMPTS, netretry.ATTEMPTS), ([_Resp(status=302)], 1)):
            ok_x, nx = pub(phone.Mailbox(TOPIC, PIN, tmpdir(), cos=COS), BIG, *errs); ps = [b2 for _, b2 in nx.posts()]
            cos_fb.append((ok_x, nx.methods().count("PUT") == puts, len(ps) > 1 and all("gzp" in json.loads(p) for p in ps)))
    finally: netretry._sleep = sv_ns
    c_cfg = phone.state_cos(types.SimpleNamespace(cos_secret_id="a", cos_secret_key="b", cos_bucket="ark-evidence-1", cos_region="ap-shanghai"))
    check("COS大状态/小状态/退回切片",
          ((key, phone.state_key("  TOPIC-ABC \n"), TOPIC in key,
            phone.state_cos(types.SimpleNamespace(cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="")), (c_cfg.host, c_cfg.prefix)),
           (ok_c, [(m, u2.split("/")[2]) for u2, m, _, _ in nc.sent], url, put_h.get("x-cos-acl"), put_h.get("cache-control"),
            put_h.get("authorization", "").startswith("q-sign-algorithm=sha1&q-ak=AKIDtest"), (back or {}).get("kind"), (back or {}).get("body") == BIG,
            no_ts(put_b) == no_ts(phone.pack(PIN, BIG, "state", gz=True)), "gz" in json.loads(put_b),
            (np[0], len(np), abs(int(np[1]) - t0) <= 2, int(np[2]) == len(put_b), len(note) < 64), note_h.get("title"),
            phone.unpack(PIN, note.decode()), cmb.quota.count("state")),
           (ok_cs, ncs.methods(), ncs.sent[1][2] == ncs.sent[0][2]), cos_fb,
           (pub(phone.Mailbox(TOPIC, PIN, tmpdir()), BIG)[1].methods().count("PUT"), pub(cmb, {"action": "x"}, kind="cmd")[1].methods())),
          (("state/" + hashlib.sha256(TOPIC.encode()).hexdigest()[:32] + ".json", key, False, None, ("ark-evidence-1.cos.ap-shanghai.myqcloud.com", "")),
           (True, [("PUT", COS.host), ("POST", "ntfy.sh")], f"https://{COS.host}/{key}", "public-read", "no-store", True,
            "state", True, True, True, ("state", 3, True, True, True), "state", None, 1),
           (True, ["PUT", "POST"], True), [(True, True, True)] * 3, (0, ["POST"])))

    # fetch + stale cmd + listen + close
    def msg_lines(*items):
        nw = int(time.time()); return _ntfy_lines(*({"id": mid, "time": nw, "event": "message", "message": m} for mid, m in items))
    def fetched(box, data): n = _Net(_Resp(data)); return _with_net(n, box.fetch), n
    mb_sd = tmpdir(); mb2 = phone.Mailbox(TOPIC, PIN, mb_sd)
    lines = msg_lines(("m1", phone.pack(PIN, {"action": "run_now", "queue": "早班"})), ("m2", phone.pack("0000", {"action": "run_now"})),
                      ("m3", phone.pack(PIN, {"at": 1}, "state")), ("m4", "非JSON"), ("m5", phone.pack(PIN, {"action": "skip_shutdown"}))) + _ntfy_lines({"event": "keepalive"})
    got, nf = fetched(mb2, lines); mb2.dispatch_backlog(got, lambda c: None)  # 读回来只是候选，逐条执行时才认领记账
    logs = _hook(phone.log, _Logs(), logging.INFO); now = int(time.time())
    def raw_cmd(body, ts, pin=PIN, kind="cmd"): return json.dumps({"v": 1, "kind": kind, "pin": pin, "ts": ts, "body": body})
    OLD = raw_cmd({"action": "refresh"}, now - phone.MAX_AGE - 3600)
    stale_sd = tmpdir(); smb = phone.Mailbox(TOPIC, PIN, stale_sd)
    bl = msg_lines(("m-old", OLD), ("m-new", raw_cmd({"action": "refresh"}, now - 60)), ("m-foreign", raw_cmd({}, now - phone.MAX_AGE - 3600, pin="0000")), ("m-state", raw_cmd({}, now - 60, kind="state")))
    gs1 = _with_net(_Net(_Resp(bl)), smb._read_backlog); smb.dispatch_backlog(gs1, lambda c: None); smb2 = phone.Mailbox(TOPIC, PIN, stale_sd); b_old = sum("太老了" in x for x in logs.lines())
    gs2 = _with_net(_Net(_Resp(bl)), smb2._read_backlog); d_old = sum("太老了" in x for x in logs.lines()) - b_old
    live_sd = tmpdir(); lmb = phone.Mailbox(TOPIC, PIN, live_sd); cs = []
    _with_net(_Net(_Resp(msg_lines(("s-old", OLD)))), lambda: lmb.listen(lambda c: None, lambda: (cs.append(1), len(cs) > 2)[1], lambda cmds: lmb.dispatch_backlog(cmds, lambda c: None)))
    phone.log.removeHandler(logs)
    got_l: list = []; mb3 = phone.Mailbox(TOPIC, PIN, tmpdir())
    nl = _Net(_Resp(msg_lines(("s1", phone.pack("9999", {"action": "run_now"})), ("s2", phone.pack(PIN, {"at": 1}, "state")),
                              ("s3", phone.pack(PIN, {"action": "run_now", "queue": "早班"})), ("s3", phone.pack(PIN, {"action": "run_now", "queue": "早班"})))))
    _with_net(nl, lambda: mb3.listen(got_l.append, lambda: bool(got_l) and not nl.queue, lambda cmds: mb3.dispatch_backlog(cmds, got_l.append)))
    r = _Resp(b""); mb3._resp = r; mb3.close(); mb3.close()
    check("fetch/stale/listen/close",
          ((_bare(got), [(x["_meta"]["ntfy_id"], x["_meta"]["via"], isinstance(x["_meta"]["sent"], int)) for x in got], "poll=1" in nf.sent[0][0],
            fetched(mb2, lines)[0], sorted(mb2._seen), phone.SEEN_KEEP >= 2000, fetched(phone.Mailbox(TOPIC, PIN, mb_sd), lines)[0],
            _bare(fetched(mb2, lines + msg_lines(("m9", phone.pack(PIN, {"action": "debug_mode"}))))[0]),
            _with_net(_Net(urllib.error.URLError("err")), mb2.fetch), _with_net(_Net(), off.fetch)),
           ([c["_meta"]["ntfy_id"] for c in gs1], sorted(smb._seen), "m-old" in smb2._seen, gs2, d_old, lmb._seen, phone.Mailbox(TOPIC, PIN, live_sd)._seen),
           (_bare(got_l), [x["_meta"]["via"] for x in got_l], "since=" in nl.sent[0][0], r.closed, mb3._resp)),
          (([{"action": "run_now", "queue": "早班"}, {"action": "skip_shutdown"}], [("m1", "backlog", True), ("m5", "backlog", True)],
            True, [], ["m1", "m5"], True, [], [{"action": "debug_mode"}], [], []),
           (["m-new"], ["m-new", "m-old"], True, [], 0, ["s-old"], ["s-old"]), ([{"action": "run_now", "queue": "早班"}], ["live"], True, True, None)))

    # Quota + Heartbeat cadence + StatePusher + blind + mark + day sim + unwritable dir
    hb = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None)
    w_seq = [hb.watched()]; hb.watch(); w_seq.append(hb.watched()); hb._lease = time.time() - 1; w_seq.append(hb.watched())
    t_0 = hb.sent_today()
    for _ in range(3): hb.beat()
    ivs = [hb.interval()]; hb.quota.add("state", phone.HB_FAST_UNTIL - 4); ivs.append(hb.interval())
    hb.quota.add("state"); ivs.append(hb.interval()); hb.quota.add("state", phone.HB_SLOW_UNTIL - phone.HB_FAST_UNTIL); ivs.append(hb.interval())
    qf = hb.quota._file(); qf.write_text("bad", encoding="utf-8"); bad_q = (hb.sent_today(), hb.quota.total()); qf.unlink(); miss_q = hb.quota.total()
    bj8 = datetime(2026, 10, 2, tzinfo=timezone.utc).timestamp(); hb.quota.add("hb", 2); hb.quota.mark_full()
    dead = phone.Heartbeat(TOPIC, tmpdir(), post=lambda *_: (_ for _ in ()).throw(OSError("断")))
    fp, fhb = [], phone.Heartbeat("t", tmpdir(), post=lambda p, t: fp.append(p)); fhb.quota.mark_full()
    sent_b, hb2 = [], phone.Heartbeat("t", tmpdir(), post=lambda p, t: sent_b.append(p)); cad = []
    for more in (None, lambda: phone.HB_FAST_UNTIL, lambda: phone.HB_SLOW_UNTIL - hb2.quota.total()):
        if more: hb2.quota.add("state", more())
        cad.append((hb2.beat(), sent_b[-1]))
    hb2.quota.add("state", phone.HB_STOP_AT - hb2.quota.total())
    qsd = tmpdir(); qmb = phone.Mailbox(TOPIC, PIN, qsd); qmb.RETRY_AFTER = 0; nq = _Net(); _with_net(nq, lambda: qmb.publish(payload)); npc = len(nq.sent)
    n429 = _Net(_ntfy_err(429, 42908, "daily")); ok429 = _with_net(n429, lambda: qmb.publish(payload))
    rmb = phone.Mailbox(TOPIC, PIN, tmpdir()); rmb.RETRY_AFTER = 0; _with_net(_Net(_ntfy_err(429, 42901, "many")), lambda: rmb.publish({"at": 1}))
    check("心跳档位/账本/42908/42901",
          ((w_seq, t_0, hb.sent_today(), ivs,
            0 < phone.HB_FAST_UNTIL < phone.HB_SLOW_UNTIL < phone.HB_STOP_AT < phone.NOTICE_STOP_AT < phone.NTFY_DAILY_LIMIT,
            phone.NTFY_DAILY_LIMIT - phone.HB_SLOW_UNTIL >= 60, phone.HB_SLOW_SEC >= 10 * phone.HEARTBEAT_SEC,
            bad_q, miss_q, phone.Quota.day(bj8 - 60), phone.Quota.day(bj8), phone.Quota.day() in qf.name,
            hb.quota.total(), (dead.beat(), dead.sent_today()), (fhb.beat(), fp)),
           (cad, sent_b[-1].decode(), hb2.beat(), len(sent_b)),
           (qmb.quota.count("state"), phone.Heartbeat(TOPIC, qsd).quota.total(), ok429, len(n429.sent), qmb.quota.full(), qmb.quota.count("state"), rmb.quota.full())),
          (([False, True, False], 0, 2, [phone.HEARTBEAT_SEC, phone.HEARTBEAT_SEC, phone.HB_SLOW_SEC, phone.HB_CRAWL_SEC],
            True, True, True, (0, 0), 0, "2026-10-01", "2026-10-02", True, 2, (False, 0), (False, [])),
           ([(True, b"hb 30"), (True, b"hb 300"), (True, b"hb 1800")], f"hb {hb2.interval()}", False, 3),
           (npc, npc, False, 1, True, npc, False)))

    pushed: list[str] = []; pusher = phone.StatePusher(lambda w: pushed.append(w) or True)
    a0 = pusher.answered(time.time()); pusher("开机"); td = pusher._done; pusher("改完配置")
    fp_p = phone.StatePusher(lambda w: False); fp_p("开机"); p_ans = [pusher.answered(x) for x in (td - 10800, td + 4, td + phone.REFRESH_ANSWERED_SEC, td + phone.REFRESH_ANSWERED_SEC + 1, None)]
    p_after = list(pushed); pushed.clear()
    with pusher.held():
        for w in ("改完配置", "改完配置", "红按钮"): pusher(w)
        during = list(pushed)
    merged = list(pushed); pushed.clear()
    with pusher.held(): pass
    empty_h = list(pushed); inside, rel = threading.Event(), threading.Event()
    def _holder():
        with pusher.held(): pusher("改完配置"); inside.set(); rel.wait(5)
    th = threading.Thread(target=_holder); th.start(); inside.wait(5)
    r_st, r_sh = pusher(phone.STOP_WHY), pusher("关机前"); mid_p = list(pushed); rel.set(); th.join(5)
    check("StatePusher窗口/held/停止前旁路",
          (a0, p_after, p_ans, phone.REFRESH_ANSWERED_SEC < 30, fp_p.answered(time.time()), during, merged, empty_h, r_st, r_sh, mid_p, pushed),
          (False, ["开机", "改完配置"], [True, True, True, False, True], True, False, [], ["改完配置、红按钮（3 次合成一次）"], [],
           True, True, [phone.STOP_WHY, "关机前"], [phone.STOP_WHY, "关机前", "改完配置"]))

    def mark_disk(d): return StateStore(Path(d)).get("queues", "phone_mark")
    def mb_marked(h): d = tmpdir(); StateStore(d).set("queues", "phone_mark", now - h * 3600); return d, phone.Mailbox(TOPIC, PIN, d)
    b0 = tmpdir(); b1, mb_gap = mb_marked(13); st_g = phone.mailbox_status(b1)
    pcfg = types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()), okww_dir=str(tmpdir()))
    with _patched((snapshot, "read_runtime", lambda: {}), (plan, "plan_blocks", lambda d: {"read": False, "maintenance": [], "blocks": []})): in_pl = phone.state_payload(pcfg, b1)["relay"].get("信箱空窗")
    mb_gap._note_blind(now + 3600); b3 = tmpdir()
    StateStore(b3).set("queues", "phone_blind", [{"from": i, "to": i + 1, "boot": i + 2} for i in range(phone.BLIND_KEEP)])
    StateStore(b3).set("queues", "phone_mark", now - 20 * 3600); phone.Mailbox(TOPIC, PIN, b3); kept = StateStore(b3).get("queues", "phone_blind")
    b4 = tmpdir(); mb_m = phone.Mailbox(TOPIC, PIN, b4)
    fetched(mb_m, _ntfy_lines({"event": "message", "id": "x1", "time": now - 10800, "message": phone.pack(PIN, {"at": 1}, "state")}))
    sv = mark_disk(b4); mb_m._mark = sv + 60; mb_m._save_mark(); m_sk = mark_disk(b4)
    mb_m._mark = sv + phone.MARK_SAVE_SEC; mb_m._save_mark(); m_ht = mark_disk(b4); mb_m._mark = sv + phone.MARK_SAVE_SEC + 30; mb_m.close()
    b5 = tmpdir(); mb5 = phone.Mailbox(TOPIC, PIN, b5); mb5._wait = lambda _s: False
    _with_net(_Net(urllib.error.URLError("err"), urllib.error.URLError("err")), mb5.fetch)
    check("空窗与mark落盘",
          ((phone.NTFY_CACHE_SEC, phone.Mailbox(TOPIC, PIN, b0).blind, phone.mailbox_status(b0), mb_gap.blind["from"], abs(mb_gap.blind["to"] - (now - 11 * 3600)) <= 5,
            [(g["从"], abs(g["到"] - (now - 12 * 3600)) <= 5, abs(g["开机"] - now) <= 5) for g in st_g], mb_gap.report()["blind"] == mb_gap.blind,
            in_pl == st_g, len(StateStore(b1).get("queues", "phone_blind")), mb_marked(11)[1].blind, phone.Mailbox("", "", b1).blind, (len(kept), kept[-1]["from"])),
           (abs((sv or 0) - (now - 300)) <= 5, m_sk, m_ht, mark_disk(b4), phone.Mailbox(TOPIC, PIN, b4)._prev_mark, mark_disk(b5))),
          ((12 * 3600, None, [], now - 13 * 3600, True, [(now - 13 * 3600, True, True)], True, True, 1, None, None, (phone.BLIND_KEEP, now - 20 * 3600)),
           (True, sv, sv + phone.MARK_SAVE_SEC, sv + phone.MARK_SAVE_SEC + 30, sv + phone.MARK_SAVE_SEC + 30, None)))

    big13 = {"at": 1, "options": {"x": base64.b64encode(os.urandom(9600)).decode()}}; nd = _Net()
    _with_net(nd, lambda: phone.Mailbox("t", PIN, tmpdir()).publish(big13)); PIECES = len(nd.sent)
    day = phone.Heartbeat("t", tmpdir(), post=lambda p, t: None); day.quota.add("state", PIECES * 3)
    OPEN_S = 4 * 3600; ev_at = {int(i * OPEN_S / 21) for i in range(21)} | {int((i + 0.5) * OPEN_S / 5) for i in range(5)}; lb = -10 ** 9
    for t in range(OPEN_S):
        if t in ev_at: day.quota.add("state", PIECES)
        if t - lb >= day.interval(): day.quota.add("hb"); lb = t
    day.quota.add("state", PIECES)
    qh = _Logs(); phone.log.addHandler(qh)
    try:
        nw = tmpdir() / "file"; nw.write_text("x", encoding="utf-8")
        qa, qb = phone.Quota(nw / "state"), phone.Quota(nw / "state"); qres = (qa.mark_full("a"), qa.mark_full("b"), qb.mark_full("c"))
    finally: phone.log.removeHandler(qh)
    check("全日模拟+不可写目录去重",
          (PIECES, day.quota.total() <= phone.NTFY_DAILY_LIMIT - 20, qres, sum("额度用完" in m for m in qh.warnings()), qa.full(), qb.full(), qa.stops_beats()),
          (4, True, (True, False, False), 1, True, True, True))

    # Real local HTTP stream close()
    stopping, held = threading.Event(), threading.Event()
    class Stream(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "application/x-ndjson; charset=utf-8"); self.end_headers()
            try:
                self._line("open"); held.set()
                while not stopping.wait(5.0): self._line("keepalive")
            except OSError: return
        def _line(self, ev):
            self.wfile.write((json.dumps({"id": f"k{time.time_ns()}", "time": int(time.time()), "event": ev, "topic": self.path.split("/")[1]}) + "\n").encode()); self.wfile.flush()
        def log_message(self, *a): pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stream); srv.daemon_threads = True; threading.Thread(target=srv.serve_forever, daemon=True).start()
    orig_ntfy = phone.NTFY; phone.NTFY = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        box = phone.Mailbox("close-test", PIN, tmpdir()); stop = threading.Event()
        lt = threading.Thread(target=box.listen, args=(lambda b: None, stop.is_set, lambda cmds: None), daemon=True); lt.start()
        h_ok = held.wait(5); end = time.time() + 5
        while not box.connected and time.time() < end: time.sleep(0.01)
        c_ok = box.connected; time.sleep(0.3); stop.set(); tc = time.time(); box.close(); took = time.time() - tc; lt.join(2.5)
        check("真流close()<2.5s", (h_ok, c_ok, took < 2.5, lt.is_alive()), (True, True, True, False))
    finally: phone.NTFY = orig_ntfy; stopping.set(); srv.shutdown(); srv.server_close()


def _part_phone_quiet():  # noqa: C901
    """Phone channel WARNING/INFO discipline, retries, COS fallback, outages, and real errwatch."""
    from ark_relay.core import notify as netretry, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch, phone
    from ark_relay.features.evidence import Cos

    netretry._sleep = lambda s: None; DOWN = netretry.ATTEMPTS
    COS = Cos("AKIDtest", "secret", "ark-evidence-1", "ap-shanghai")
    STATE, PUSHES = tmpdir("phone-quiet-"), Pushes()
    WATCH = errwatch.ErrorKindAlert(PUSHES, state_dir=STATE, known={}, pace=0, retry=(0.05,))
    logs = _Logs()
    for lg in (phone.log, netretry._log_netretry): _hook(lg, logs, propagate=False); lg.addHandler(WATCH)

    def pushed(want=0):
        end = time.time() + 3.0
        while time.time() < end and (WATCH.pending() or len(PUSHES.sent) < want): time.sleep(0.02)
        time.sleep(0.1); return [b for _, b in PUSHES.sent]
    def settled():
        WATCH.drain(timeout=10.0)
        if WATCH.pending(): raise AssertionError("errwatch pending")
        return len(PUSHES.sent)
    def daily(): return errwatch.daily_section(STATE, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
    def warned_ok(word):
        rec = [m for m in logs.warnings() if word in m]; first = rec[0].splitlines()[0] if rec else ""; settled()
        rows = errwatch.day_faults(STATE, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
        row = next((r for r in rows if r.get("line") == first[:200]), {}) if rec else {}
        return (len(rec), texts.plain(first), int(row.get("pushed") or 0) >= 1, bool(row.get("recovered")))
    def quota_full(): return _ntfy_err(429, 42908, "limit reached: daily message quota reached")
    def mailbox(cos=None, sd=None):
        mb = phone.Mailbox(TOPIC, PIN, sd or tmpdir(), cos=cos); mb.RETRY_AFTER, mb.slept = 1, []; mb._sleep = mb._wait = mb.slept.append; return mb
    def box(*ans, cos=None, sd=None): mb, net = mailbox(cos, sd), _Net(*ans); _use_net(net); logs.clear(); return mb, net
    def timeouts(n=2): return [TimeoutError("The read operation timed out") for _ in range(n)]
    BIG = {"at": 1, "options": {"x": base64.b64encode(os.urandom(9600)).decode()}}

    # a: 42908 quota once + b: COS delivered
    d = tmpdir(); mb, net = box(quota_full(), sd=d); r0 = mb.publish({"at": 1}); mb.publish({"at": 2}); mb.publish({"at": 3})
    beats = []; hb = phone.Heartbeat(TOPIC, d, post=lambda p, t: beats.append(t)); hb.beat(); hb.bye()
    w_a1 = [("额度用完" in m) for m in logs.warnings()]; logs.clear()
    d2 = tmpdir(); raw = phone.Heartbeat(TOPIC, d2, account=lambda: {}); raw.url = "https://ntfy.sh/x-hb"
    _use_net(_Net(quota_full())); raw.beat(); _use_net(_Net()); mailbox(sd=d2).publish({"at": 1})
    check("a:42908一天1WARN", (r0, w_a1, len(net.sent), beats, len(logs.warnings())), (False, [True], 1, [], 1))

    mb, _ = box(_Resp(), *timeouts(), cos=COS); b1 = (mb.publish(BIG), warned_ok("没发到手机信箱，状态已存到腾讯云"), "状态的通知没发到手机信箱" in daily() and "自己好了，只进日报" not in daily())
    mb, _ = box(*[urllib.error.HTTPError("https://cos", 503, "busy", {}, None)] * DOWN, _Resp(), cos=COS); b2 = (mb.publish({"at": 1}), warned_ok("状态没存上腾讯云，这一份改走手机信箱发到了"))
    mb, net = box(urllib.error.HTTPError("https://cos", 503, "busy", {}, None), _Resp(), _Resp(), cos=COS); b3 = (mb.publish({"at": 1}), net.methods(), logs.warnings(), bool(logs.infos("第一次没成，第 2 次成了")))
    mb, net = box(cos=COS, sd=tmpdir()); mb.quota.mark_full("测试"); logs.clear(); b4 = (mb.publish(BIG), net.methods(), logs.warnings())
    check("b:COS投递四态", (b1, b2, b3, b4), ((True, (1, [], True, False), True), (True, (1, [], True, False)), (True, ["PUT", "PUT", "POST"], [], True), (True, ["PUT"], [])))

    # c: timeout last_error + d: retry rules + e: pieces
    mb, _ = box(*timeouts()); c1 = (mb.publish({"at": 1}), logs.warnings(), "timed out" in mb.last_error and "试了 2 次" in mb.last_error, mb.slept)
    mb, _ = box(*[urllib.error.URLError("timed out")] * DOWN, TimeoutError("t1"), TimeoutError("t2"), cos=COS); c2 = (mb.publish({"at": 1}), "腾讯云 COS" in mb.last_error and "ntfy" in mb.last_error)
    mb, net = box(_ntfy_err(429, 42901, "many", {"Retry-After": "7"}), _Resp()); d1 = (mb.publish({"at": 1}), len(net.sent), mb.slept, logs.warnings(), bool(logs.infos("发到手机信箱第一次没成")))
    mb, net = box(_ntfy_err(502), _Resp()); d2 = (mb.publish({"at": 1}), len(net.sent), mb.slept)
    d3 = [(lambda mb_n: (mb_n[0].publish({"at": 1}), len(mb_n[1].sent)))(box(ans)) for ans in (_ntfy_err(400, 40001, "bad"), quota_full())]
    mb, net = box(_Resp(), _ntfy_err(502), _Resp(), _Resp(), _Resp()); ok_e = mb.publish(BIG); pcs = [json.loads(b) for _, b in net.posts()]
    e1 = (ok_e, logs.warnings(), bool(logs.infos("发到手机信箱第一次没成")), len({p["sid"] for p in pcs}), sorted({p["i"] for p in pcs}))
    mb, net = box(_Resp(), TimeoutError("t1"), TimeoutError("t2")); e2 = (mb.publish(BIG), len(net.sent), logs.warnings(), "第 2 片" in mb.last_error)
    check("c/d/e超时重试切片", (c1, c2, d1, d2, d3, e1, e2),
          ((False, [], True, [1]), (False, True), (True, 2, [7], [], True), (True, 2, [1]), [(False, 1), (False, 1)], (True, [], True, 1, [0, 1, 2, 3]), (False, 3, [], True)))

    # f: boot backlog transient retry (1st timeout -> 2nd ok, 0 warnings) + non-retryable 400/42908 + late catchup
    now = int(time.time())
    b_line = _ntfy_lines({"id": "br1", "time": now - 60, "event": "message", "message": phone.pack(PIN, {"action": "skip_today", "queue": "早班"})})
    mb_r, net_r = box(*timeouts(1), _Resp(b_line))
    got_r = mb_r.fetch()
    f_retry = ([c.get("action") for c in got_r], mb_r.backlog_missed, len(net_r.sent), mb_r.slept,
               logs.warnings(), bool(logs.infos("开机读手机信箱第一次没成")))
    mb_q, net_q = box(quota_full())
    got_q = mb_q.fetch()
    f_quota = (got_q, mb_q.backlog_missed, len(net_q.sent), mb_q.quota.full())
    mb_4, net_4 = box(_ntfy_err(400, 40001, "bad"))
    got_4 = mb_4.fetch()
    f_400 = (got_4, mb_4.backlog_missed, len(net_4.sent))
    check("f0:开机补读瞬态超时重试1次即恢复，42908/400不重试",
          (f_retry, f_quota, f_400),
          ((["skip_today"], False, 2, [1], [], True), ([], True, 1, True), ([], True, 1)))

    mb, _ = box(*timeouts()); f0 = (mb.fetch(), logs.warnings(), mb.backlog_missed, "试了 2 次" in mb.backlog_why, mb.slept)
    net = _Net(_Resp(_ntfy_lines({"id": "b1", "time": now - 3600, "event": "message", "message": phone.pack(PIN, {"action": "skip_today", "queue": "早班"})})),
               _Resp(_ntfy_lines({"id": "o", "time": now, "event": "open"}, {"id": "s1", "time": now, "event": "message", "message": phone.pack(PIN, {"action": "debug_mode", "days": 1})})))
    _use_net(net); backlog, live, noted = [], [], []
    PUSHES.note_alarm = noted.append
    try:
        mb.listen(live.append, lambda: not net.queue and len(live) >= 1, on_backlog=backlog.extend)
    finally:
        del PUSHES.note_alarm
    check("f:补读走backlog恢复闭环仅记INFO不误报群也不锁留机",
          (f0, [(b.get("action"), b["_meta"]["via"]) for b in backlog], [b.get("action") for b in live],
           "poll=1" in net.sent[0][0], "poll=1" in net.sent[1][0], mb.backlog_missed,
           logs.warnings(), any("开机时没读到手机信箱" in m and "timed out" in m for m in logs.infos()), noted),
          (([], [], True, True, [1]), [("skip_today", "backlog")], ["debug_mode"], True, False, False, [], True, []))

    # 手机通道短断自动重连（warned=False, fault 非空）闭环同样仅记 INFO 不刷 WARNING
    logs.clear()
    phone.Mailbox._connected(time.time() - 12, "HTTP 502", False)
    check("f2:手机通道自动重连闭环记INFO不报群",
          (logs.warnings(), any("手机通道断过" in m and "HTTP 502" in m for m in logs.infos())),
          ([], True))
    logs.clear()

    class Idle(_Resp):
        def __iter__(self): yield from io.BytesIO(self._body); raise TimeoutError("The read operation timed out")
    t = int(time.time()) - 100
    mb, net = box(_Resp(_ntfy_lines({"id": "o", "time": t, "event": "open"}, {"id": "k", "time": t + 45, "event": "keepalive"})),
                  *timeouts(1), _ntfy_err(502), urllib.error.URLError(ConnectionResetError(10054, "reset")),
                  _Resp(_ntfy_lines({"id": "o2", "time": t + 90, "event": "open"})), TimeoutError("again"))
    mb.listen(lambda b: None, lambda: len(net.sent) >= 6, on_backlog=lambda cmds: None)
    g1 = (warned_ok("手机通道连不上手机信箱"), len(logs.infos("手机通道断了")), [u.split("since=")[1] for u, *_ in net.sent[1:4]], bool(logs.infos("期间报过群")), [m for m in logs.warnings() if "手机通道断过" in m])
    mb, net = box(Idle(_ntfy_lines({"id": "o", "time": t, "event": "open"})), _Resp(_ntfy_lines({"id": "o2", "time": t + 90, "event": "open"})), TimeoutError("again"))
    mb.listen(lambda b: None, lambda: len(net.sent) >= 3, on_backlog=lambda cmds: None); g2 = (logs.warnings(), len(logs.infos("手机通道断了")), bool(logs.infos("又连上了")))
    mb, net = box(TimeoutError("t1"), _ntfy_err(502), TimeoutError("t3"), _Resp(b""), TimeoutError("t5")); mb.OUTAGE_SEC = 0; bf = settled()
    mb.listen(lambda b: None, lambda: len(net.sent) >= 4, on_backlog=lambda cmds: None); w0 = (logs.warnings() or [""])[0]
    g3 = (len(logs.warnings()), "手机通道连不上手机信箱" in w0 and "手机发的指令到不了" in w0, len(pushed(bf + 1)) - bf, bool(logs.infos("期间报过群")))
    check("g:断线/Idle/持续断线", (g1, g2, g3), (((1, [], True, False), 2, [str(t + 15)] * 3, True, []), ([], 1, True), (1, True, 1, True)))

    # h: COS beat + i: ntfy_account + j: budget
    logs.clear(); net = _Net(urllib.error.URLError("timed out")); _use_net(net)
    hb = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None, cos=COS)
    h1 = (hb.beat(), net.methods().count("PUT"), len(logs.warnings())); _use_net(_Net()); h1b = (hb.cos_beat(), len(logs.warnings()), bool(logs.infos("心跳又写得进腾讯云了")), bool(logs.infos("期间报过群")))
    logs.clear(); hb2 = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None, cos=COS); _use_net(_Net(*[urllib.error.URLError("timed out")] * 3)); bf = settled()
    for _ in range(3): hb2.cos_beat()
    w0 = (logs.warnings() or [""])[0]; np_h = len(pushed(bf + 1)) - bf; _use_net(_Net()); hb2.cos_beat()
    h2 = (len(logs.warnings()), all(w in w0 for w in ("写进腾讯云存储", "从 ", "上一跳")), np_h, bool(logs.infos("期间报过群")))
    logs.clear(); q = phone.Quota(tmpdir()); q.add("hb", 5); s1 = q.sync({"stats": {"messages": 240, "messages_remaining": 10}}); t1 = q.total(); q.add("state")
    q2 = phone.Quota(tmpdir()); q2.sync({"stats": {"messages": 250, "messages_remaining": 0}}); q2_w = len(logs.warnings())
    hb3 = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None, account=lambda: {"stats": {"messages": 150, "messages_remaining": 100}}); hb3.sync_quota()
    na = _Net(_Resp(json.dumps({"limits": {"messages": 250}, "stats": {"messages": 12, "messages_remaining": 238}}).encode())); _use_net(na)
    acct_msg = phone.ntfy_account()["stats"]["messages"]
    mb_j, nj = box(cos=COS, sd=tmpdir()); mb_j.quota.add("hb", phone.NOTICE_STOP_AT); j1 = (mb_j.publish(BIG), nj.methods())
    beats = []; hb4 = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: beats.append(t), cos=COS); hb4.quota.add("state", phone.HB_STOP_AT)
    nj2 = _Net(); _use_net(nj2); j2 = (hb4.beat(), beats, nj2.methods(), json.loads(nj2.sent[0][2])["every"] >= phone.HB_SLOW_SEC)
    check("h/i/j:COS心跳+ntfy_account+预算线",
          (h1, h1b, h2, (s1, t1, (q.total(), q.own()), q.stops_beats(), phone.Quota(tmpdir()).sync({"error": "x"}), (q2.full(), q2_w),
                         hb3.interval(), acct_msg, na.sent[0][:2],
                         phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: None)._account, phone.Heartbeat(TOPIC, tmpdir())._account), j1, j2),
          ((True, 1, 1), (True, 1, True, True), (1, True, 1, True),
           (240, 240, (241, 6), True, None, (True, 1), phone.HB_SLOW_SEC, 12, ("https://ntfy.sh/v1/account", "GET"), None, phone.ntfy_account),
           (True, ["PUT"]), (False, [], ["PUT"], True)))


def _part_phone_channel_and_queue():  # noqa: C901
    """Boot channel, cmd gate, CmdQueue/D207/Engine.tick, receipts, stamp/sent, receipt_target."""
    _stub_win32(*_SVC, *_COM)
    os.environ.update(ARK_STATE_DIR=str(tmpdir()), SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
    import boot_stages
    from ark_relay.core import engine as engmod, plan as _plan, texts
    from ark_relay.core.config import Config, SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands as C, modes, phone, snapshot as _snap

    # 1. _start_phone_channel boot warning + late backlog estop rule
    WHY, boxes, ran = "腾讯云 COS 没存上（回 403），ntfy 也没发出去（ntfy 回 502（试了 2 次））", [], []
    class FakeBox(phone.Mailbox):
        # 真信箱只换掉联网的三处：发不出、开机积压为空、长连接只记下回调；迟到补读走真的逐条认领执行
        def __init__(self, topic, pin, sd, cos=None, cmd_cos=None):
            super().__init__(topic, pin, sd, cos=cos, cmd_cos=cmd_cos); self.last_error, self.listened = WHY, {}; boxes.append(self)
        def publish(self, body): return False
        def fetch(self): return []
        def listen(self, on_cmd, stop, on_backlog): self.listened = {"on_cmd": on_cmd, "on_backlog": on_backlog}
    def fake_make_cmd(*a, **k):
        def run(b): ran.append(b)
        run.drain = lambda: None; return run
    sv_ch = (phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas, phone._make_phone_cmd)
    phone.Mailbox, phone.Heartbeat, phone._make_phone_cmd = FakeBox, FakeHb, fake_make_cmd
    phone.state_payload, boot_stages.ensure_automas = (lambda c, d: {"at": 1}), (lambda *a, **k: True)
    logs = _hook(logging.getLogger("ark.test_phone.boot"), _Logs(), propagate=False)
    try:
        cfg = types.SimpleNamespace(phone_topic=TOPIC, phone_pin=PIN, state_dir=tmpdir(), cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="")
        started = datetime.now(timezone.utc); t0 = int(started.timestamp())
        phone._start_phone_channel(types.SimpleNamespace(stop_event=None), cfg, types.SimpleNamespace(scripts_running=lambda: False, _started_at=started),
                                   types.SimpleNamespace(send=lambda *a, **k: True), logging.getLogger("ark.test_phone.boot"))
        for _ in range(100):
            if boxes and boxes[0].listened: break
            time.sleep(0.01)
        warns, on_bl = logs.warnings(), boxes[0].listened.get("on_backlog"); logs.clear()
        on_bl([{"action": "estop", "_meta": {"via": "backlog"}}]); b_drop = (any("开机不执行" in m for _, m in logs.recs), list(ran)); logs.clear()
        on_bl([{"action": "estop", "_meta": {"via": "backlog", "ntfy_time": t0 - 60}}, {"action": "estop", "_meta": {"via": "backlog", "ntfy_time": t0 + 60}}])
        check("boot_channel告警与迟到backlog红按钮",
              (len(warns), "（开机）" in warns[0] and WHY in warns[0], b_drop, [b["_meta"]["ntfy_time"] for b in ran], sum("开机不执行" in m for _, m in logs.recs)),
              (1, True, (True, []), [t0 + 60], 1))
    finally:
        (phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas, phone._make_phone_cmd) = sv_ch
        logging.getLogger("ark.test_phone.boot").removeHandler(logs)

    # 2. Gate + CmdQueue + Engine.tick + D207 + drained failure + receipts/stamp/target
    APPLIED: list[str] = []; REAL_APPLY = C.apply_command
    def fake_apply(b):
        APPLIED.append(b["action"] + (f":{b['value']}" if "value" in b else ""))
        assert "_meta" not in b; return True, f"改好了 {b.get('value', '')}".strip()
    def make(eng, sd, notes=None, pushed=None, log=None):
        p = phone.StatePusher(lambda w: (pushed.append(w) if pushed is not None else None) or True)
        return phone._make_phone_cmd(eng, notes or _Notes(), log or Log(), FakeHb(), p, sd)
    def fresh(busy=True, **kw): d, eng = tmpdir(), _Eng(busy); return d, eng, make(eng, d, **kw)
    def finals(d): return [r for r in modes.receipts(d) if not r.get("queued")]
    def ao(rows): return [(r["action"], r["ok"]) for r in rows]
    def hm(ts): return datetime.fromtimestamp(ts, tz=SERVER_TZ).strftime("%m-%d %H:%M")

    C.apply_command = fake_apply
    try:
        d0, _, fn0 = fresh(True); APPLIED.clear(); fn0({"action": "set_config", "confirmed": True}); q0 = phone.CmdQueue(d0)
        g_res = [(APPLIED[:], [i["body"]["action"] for i in q0._read()["items"]])]; q0.path.unlink()
        for act, busy in (("skip_shutdown", True), ("debug_mode", True), ("set_config", False)):
            APPLIED.clear(); dt, _, fnt = fresh(busy); fnt({"action": act, "confirmed": True}); g_res.append((APPLIED[:], len(phone.CmdQueue(dt))))
        rec_bl = []; blog = types.SimpleNamespace(warning=lambda f, *a, **k: rec_bl.append(f % a), info=lambda *a, **k: None)
        bl_res = phone.boot_backlog([{"action": "estop"}, {"action": "skip_shutdown", "on": True}, {"action": "estop"}, {"action": "refresh"}, {"action": "watch"}], blog)
        pushed_r, ensured = [], []; pusher_r = phone.StatePusher(lambda w: pushed_r.append(w) or True)
        real_ens, boot_stages.ensure_automas = boot_stages.ensure_automas, (lambda *a, **k: ensured.append(1) or True)
        try:
            fn_r = phone._make_phone_cmd(_Eng(False), _Notes(), Log(), FakeHb(), pusher_r)
            for dt in (0, 4, -5 * 3600): fn_r({"action": "refresh", "_meta": {"ntfy_time": int(time.time()) + dt}})
            r_win = (list(pushed_r), len(ensured)); pusher_r._done -= phone.REFRESH_ANSWERED_SEC + 5
            fn_r({"action": "refresh", "_meta": {"ntfy_time": int(time.time())}}); plain_p = []
            phone._make_phone_cmd(_Eng(False), _Notes(), Log(), FakeHb(), phone.StatePusher(lambda w: plain_p.append(w) or True))({"action": "refresh"})
            r_exp = (list(pushed_r), plain_p); pushed_r.clear()
            with pusher_r.held():
                for b in ({"action": "set_config"}, {"action": "skip_shutdown", "on": True}, {"action": "refresh", "_meta": {"ntfy_time": 0}}): fn_r(b)
        finally: boot_stages.ensure_automas = real_ens
        check("gate/backlog/refresh/action_name",
              (g_res, [b["action"] for b in bl_res], len(rec_bl), "关机期间" in rec_bl[0] and "开机不执行" in rec_bl[0],
               phone.boot_backlog([], blog), phone.LIVE_ONLY_ACTIONS, r_win, r_exp, pushed_r,
               [a for a in ("set_stage", "set_medicine", "set_wait_time", "run_now", "skip_today", "debug_mode", "set_config",
                            "set_master", "weekly_boss", "skip_shutdown", "refresh", "watch", "queue", "sanity_plan") if texts.action_name(a) == "这条设置"]),
              ([([], ["set_config"]), (["skip_shutdown"], 0), (["debug_mode"], 0), (["set_config"], 0)],
               ["skip_shutdown"], 2, True, [], ("estop", "refresh", "watch"), (["手机请求"], 1), (["手机请求"] * 2, ["手机请求"]), ["改完配置（2 次合成一次）"], []))

        lines_q: list[str] = []; lg_q = types.SimpleNamespace(**dict.fromkeys(("info", "warning", "debug", "exception"), lambda f, *a, **k: lines_q.append(f % a if a else f)))
        notes, pushed = _Notes(), []; d, eng, fn = fresh(notes=notes, pushed=pushed, log=lg_q); APPLIED.clear()
        fn(_order("set_config", "m1", value="1-7")); fn(_order("skip_today", "m2", queue="晚班", day="2026-10-05")); fn(_order("weekly_boss", "m3", name="基建", on=True))
        rq, q = modes.receipts(d), phone.CmdQueue(d); fn(_order("set_config", "m1", value="1-7"))
        dup_busy = (len(q), len(modes.receipts(d)), fn.drain(), len(q))
        eng2, notes2, pushed2 = _Eng(False), _Notes(), []; fn2 = make(eng2, d, notes2, pushed2); APPLIED.clear()
        dr = fn2.drain(); rc = finals(d); ap_dr = list(APPLIED)
        eng2.busy = True; APPLIED.clear(); fn2(_order("set_config", "m1", value="1-7")); eng2.busy = False; fn2.drain()
        check("CmdQueue排队/去重/重启drain",
              ((notes.sent, [(r["action"], r["ok"], r.get("queued")) for r in rq], {r["text"] for r in rq}, all("sent" in r for r in rq), pushed,
                [i["body"]["action"] for i in q._read()["items"]], any("排队" in x for x in lines_q)),
               dup_busy, (dr, ap_dr, ao(rc), any("queued" in r for r in rc), [r.get("queued", False) for r in modes.receipts(d)],
                          all("sent" in r for r in rc), pushed2, notes2.sent, len(q), APPLIED)),
              (([], [("set_config", True, True), ("skip_today", True, True), ("weekly_boss", True, True)], {"排队中，这一趟跑完执行"}, True, ["指令排队"] * 3, [], True),
               (3, 3, 0, 3), (3, ["set_config:1-7", "skip_today", "weekly_boss"], [("set_config", True), ("skip_today", True), ("weekly_boss", True)],
                              False, [True] * 3 + [False] * 3, True, ["改完配置（3 次合成一次）"], [], 0, [])))

        d3, eng3, fn3 = fresh(); APPLIED.clear(); fn3(_order("set_config", "x1", sent=int(time.time()) - phone.MAX_AGE - 60, value="TO-5"))
        eng3.busy = False; fn3.drain(); rc3 = finals(d3)
        C.apply_command = REAL_APPLY; d4, eng4, fn4 = fresh(); os.environ["ARK_STATE_DIR"] = str(d4)
        fn4(_order("skip_today", "y1", queue="晚班", day=(datetime.now(tz=SERVER_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")))
        eng4.busy = False; fn4.drain(); rc4 = finals(d4); C.apply_command = fake_apply
        d5, _, fn5 = fresh(); APPLIED.clear(); fn5(_order("skip_shutdown", "s1", on=True)); fn5(_order("debug_mode", "s2")); ap5 = list(APPLIED)
        d6, eng6, fn6 = fresh(); APPLIED.clear(); fn6(_order("set_config", "a1", value="A")); eng6.busy = False; fn6(_order("set_config", "a2", value="B")); ap6 = list(APPLIED)
        d7, eng7, fn7 = fresh()
        for i in range(3): fn7(_order("set_config", f"b{i}", value=str(i)))
        APPLIED.clear(); eng7.busy = False; C.apply_command = lambda b: (fake_apply(b), setattr(eng7, "busy", True))[0]; make(eng7, d7).drain(); C.apply_command = fake_apply
        check("过期/skip_today/直行/顺跑/半途变忙",
              ((ao(rc3), "过期没执行" in rc3[0]["text"] and "24 小时" in rc3[0]["text"]),
               (ao(rc4), "过期" in rc4[0]["text"], list(modes.skipped_today_all(d4))),
               (ap5, len(phone.CmdQueue(d5))), (ap6, len(phone.CmdQueue(d6)), [(r.get("queued", False), r["text"][:3]) for r in modes.receipts(d6)]),
               (APPLIED, len(phone.CmdQueue(d7)))),
              (([("set_config", False)], True), ([("skip_today", False)], True, []), (["skip_shutdown", "debug_mode"], 0),
               (["set_config:A", "set_config:B"], 0, [(True, "排队中"), (False, "改好了"), (False, "改好了")]), (["set_config:0"], 2)))

        cfg_e = Config(); cfg_e.state_dir = tmpdir()
        E = engmod.Engine(cfg_e, source=types.SimpleNamespace(fetch=lambda s: []), state=State(cfg_e.state_dir), notifier=_Notes()); E._scripts_running = lambda: False
        for nm in ("_echo_farm_deadline", "_run_watch", "_flush_pending", "_weekly_gates", "_monthcard_notice",
                   "_check_missed_runs", "_maybe_interim_report", "_maybe_deferred_update", "_maybe_daily_report"): setattr(E, nm, lambda *a, **k: None)
        calls_e, seen_sd = [], []; E._observe_modes = lambda: calls_e.append("modes")
        _, eng8, fn8 = fresh(); fn8(_order("set_config", "r1", value="1-7")); eng8.busy = False
        E._phone_drain = lambda: calls_e.append("drain:" + str(fn8.drain()))
        E._maybe_shutdown = lambda *a, **k: (calls_e.append("shutdown"), seen_sd.append(list(APPLIED)))
        APPLIED.clear(); E.tick(); t_ok = (list(calls_e), list(seen_sd))
        calls_e.clear(); E._phone_drain = lambda: (_ for _ in ()).throw(RuntimeError("坏了")); E.tick(); t_err = list(calls_e)
        calls_e.clear(); E._phone_drain = None; E.tick(); t_none = list(calls_e)
        check("Engine.tick顺序/容错/None", (t_ok, t_err, t_none), ((["drain:1", "modes", "shutdown"], [["set_config:1-7"]]), ["modes", "shutdown"], ["modes", "shutdown"]))

        notes10, pushed10 = _Notes(), []; d10, eng10, fn10 = fresh(notes=notes10, pushed=pushed10); APPLIED.clear()
        fn10(_order("run_now", "n1", queue="早班")); fn10(_order("echo_farm", "n2", boss=3, until="08:30")); rc10 = modes.receipts(d10); eng10.busy = False; dr10 = fn10.drain()
        d11, eng11, fn11 = fresh(); APPLIED.clear(); fn11(_order("set_config", "p1", value="1-7")); eng11.busy = False; fn11(_order("run_now", "p2", queue="早班")); ap11 = list(APPLIED)
        d12 = tmpdir(); phone.CmdQueue(d12).add(_order("run_now", "q1", queue="早班")); APPLIED.clear(); dr12 = make(_Eng(False), d12).drain(); ap12 = list(APPLIED)
        _, eng13, fn13 = fresh(); fn13(_order("set_config", "c1", value="1-7")); eng13.busy = False; inv = []
        for step in (fn13.drain, lambda: fn13(_order("set_config", "c2", value="1-8"))):
            engmod._SCRIPTS_CACHE.update(at=time.monotonic(), val=False); step(); inv.append(engmod._SCRIPTS_CACHE["at"] < 0)
        d9 = tmpdir(); (d9 / phone.CMD_QUEUE_FILE).write_text("{坏的", encoding="utf-8")
        check("run_now/echo_farm/缓存/坏队列",
              ((len(phone.CmdQueue(d10)), ao(rc10), rc10[0]["text"], "跑完不会接着开" in rc10[1]["text"], notes10.sent, len(pushed10) >= 1, dr10),
               (ap11, len(phone.CmdQueue(d11))), (dr12, ap12, ao(modes.receipts(d12))), inv,
               (len(phone.CmdQueue(d9)), _raises(lambda: phone.CmdQueue(d9).add(_order("set_config", "z1", value="1"))),
                (d9 / phone.CMD_QUEUE_FILE).read_text(encoding="utf-8"), (d9 / (phone.CMD_QUEUE_FILE + ".bad")).read_text(encoding="utf-8"))),
              ((0, [("run_now", False), ("echo_farm", False)], "「现在就跑一趟」没执行：这时正在跑，这一趟就是", True, [], True, 0),
               (["set_config:1-7", "run_now"], 0), (1, [], [("run_now", False)]), [True, True], (0, True, "{坏的", "{坏的")))

        pushed14 = []; d14, eng14, fn14 = fresh(pushed=pushed14); t0 = int(time.time()) - 600
        fn14(_order("set_config", "e1", sent=t0, value="1-7")); fn14(_order("set_config", "e2", sent=t0 + 300, value="1-7"))
        d14_mid = (len(phone.CmdQueue(d14)), [(r.get("queued"), r["sent"]) for r in modes.receipts(d14)], list(pushed14))
        fn14(_order("set_config", "e3", value="TO-5")); eng14.busy = False; APPLIED.clear(); fn14.drain(); fin14 = finals(d14)
        eng14.busy = True; APPLIED.clear(); fn14(_order("set_config", "e2", sent=t0 + 300, value="1-7")); eng14.busy = False; fn14.drain()
        d15, _, fn15 = fresh()
        for mid, on in (("f1", True), ("f2", False), ("f3", True), ("f4", True)): fn15(_order("weekly_boss", mid, name="基建", on=on))
        with _patched((_snap, "read_runtime", lambda: {}), (_plan, "plan_blocks", lambda d: {"read": False, "maintenance": [], "blocks": []})):
            st14 = phone.state_payload(types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()), okww_dir=str(tmpdir())), d14)
        check("D207去重/开关序列/payload透传",
              (d14_mid, APPLIED, [(r["action"], r["ok"], "queued" in r) for r in fin14], fin14[0]["sent"],
               [i["body"]["on"] for i in phone.CmdQueue(d15)._read()["items"]],
               st14["relay"]["最近指令"] == modes.receipts(d14), [r.get("queued") for r in st14["relay"]["最近指令"] if r.get("queued")]),
              ((1, [(True, hm(t0)), (True, hm(t0 + 300))], ["指令排队", "指令排队"]), [], [("set_config", True, False)] * 2, hm(t0 + 300),
               [True, False, True], True, [True, True, True]))

        C.apply_command = lambda b: ((False, "刷取关卡：找不到 TO-9") if b.get("value") == "TO-9" else (True, f"刷取关卡：{b.get('value')}"))
        df, engf, nf = tmpdir(), _Eng(True), Notes3(); fnf = phone._make_phone_cmd(engf, nf, Log(), FakeHb(), phone.StatePusher(lambda w: True), df)
        fnf(_order("set_config", "m1", value="TO-9")); fnf(_order("set_config", "m2", value="1-7")); bs = list(nf.sent); engf.busy = False; fnf.drain()
        ex_res = []
        for ok_v in (False, True):
            n3 = Notes3()
            phone._phone_execute(lambda b, ok=ok_v: (ok, "msg"), n3, logging.getLogger("ark.test_phone"), lambda *a, **k: None, lambda *a, **k: None, {"action": "set_stage"}, "set_stage", None, True)
            ex_res.append((n3.sent[0][0], n3.sent[0][2], route_of(n3.sent[0][0], alert=n3.sent[0][2]) if not ok_v else "ok"))
        check("失败进群与_phone_execute路由", (bs, [(t, b, a, route_of(t, alert=a)) for t, b, a in nf.sent], ao(finals(df)), ex_res),
              ([], [(texts.CONFIG_FAILED, "刷取关卡：找不到 TO-9", True, "group")], [("set_config", False), ("set_config", True)],
               [(texts.CONFIG_FAILED, True, "group"), (texts.CONFIG_CHANGED, False, "ok")]))

        # Receipts + stamp/sent + receipt_target
        dr_dir = tmpdir(); r_emp = modes.receipts(dr_dir)
        modes.add_receipt(dr_dir, "skip_shutdown", True, "ok"); modes.add_receipt(dr_dir, "set_stage", False, "bad"); r2 = modes.receipts(dr_dir)
        for i in range(20): modes.add_receipt(dr_dir, "x", True, str(i))
        grab = _hook(phone.log, _Logs(), logging.INFO)
        T = int(datetime(2026, 9, 30, 8, 46, 23, tzinfo=SERVER_TZ).timestamp())
        ENV, SKIP, SAID = {"id": "rkCjnh9nJkyU", "time": T + 2, "event": "message"}, {"action": "skip_today", "queue": "晚班"}, "跳过晚班"
        body = phone.stamp({"ts": T, "body": dict(SKIP)}, ENV, "live"); ln = grab.lines()[-1]; nb = len(grab.lines())
        phone.stamp({"ts": T, "body": {"action": "refresh"}}, ENV, "live"); phone.stamp({"ts": T, "body": {"action": "watch"}}, ENV, "live"); na = len(grab.lines())
        def run_s(sb):
            ds, got = tmpdir(), []; C.apply_command = lambda b: (got.append(dict(b)), (True, SAID))[1]
            phone._make_phone_cmd(_Eng(False), _Notes(), Log(), FakeHb(), lambda *_: None, ds)(sb); return got, modes.receipts(ds)[-1]
        g1, r_lv = run_s(phone.stamp({"ts": T, "body": dict(SKIP)}, ENV, "live"))
        g2, r_bl = run_s(phone.stamp({"ts": T, "body": dict(SKIP)}, ENV, "backlog")); bl_ln = grab.lines()[-1]
        g3, r_ol = run_s(dict(SKIP)); u_old = phone.unpack("p", json.dumps({"v": 1, "kind": "cmd", "pin": "p", "ts": T, "body": {"action": "x"}}), now=T + 30 * 3600)
        old_ln = grab.lines()[-1]; phone.log.removeHandler(grab)
        T2, MENU, MODE = 1762570800, "终末地:AutoEssence/AutoEssenceMenu", "终末地:AutoEssence/AutoEssenceObtainMode"
        dt1, dt2 = tmpdir(), tmpdir(); modes.add_receipt(dt1, "set_master", True, "a", sent=T2, target=MENU); modes.add_receipt(dt1, "set_master", True, "b", sent=T2 + 1, target=MODE); modes.add_receipt(dt2, "refresh", True, "已刷新")
        g_t1, g_t2 = json.loads((dt1 / modes._RECEIPTS).read_text(encoding="utf-8")), json.loads((dt2 / modes._RECEIPTS).read_text(encoding="utf-8"))
        seen_t = []
        phone._phone_execute(lambda b: (True, "改好了"), _Notes(), logging.getLogger("ark.test_phone"), lambda *a, **k: None,
                             lambda a, s, ok, m, **k: seen_t.append((a, s, k.get("target"), k.get("cmd_id"))), {"action": "set_config", "script": "MAA", "path": "Stage.Stage", "value": "1-7"}, "set_config", T2, True,
                             meta={"cmd_id": "1762570800123-ab"})
        check("回执/stamp/receipt_target",
              ((r_emp, [(x["action"], x["ok"]) for x in r2], all(len(x["at"]) == 11 for x in r2), len(modes.receipts(dr_dir)), modes.receipts(dr_dir)[-1]["text"]),
               (ln.startswith("📱 收到手机指令 skip_today："), all(p in ln for p in ("09-30 08:46:23 发出", "ntfy 09-30 08:46:25 收到", "rkCjnh9nJkyU")),
                ln.endswith("在线收到"), (body["_meta"]["sent"], body["_meta"]["ntfy_id"], body["_meta"]["via"]), {k: v for k, v in body.items() if k != "_meta"}, na == nb),
               (g1, r_lv.get("sent"), r_lv["text"], g2, r_bl.get("sent"), r_bl["text"], bl_ln.endswith("开机读信箱积压"), g3, "sent" in r_ol, u_old, "09-30 08:46:23 发出" in old_ln),
               ([r["sent"] for r in g_t1], [r["ts"] for r in g_t1], [r["target"] for r in g_t1], sorted(g_t1[0]), sorted(g_t2[0]),
                [phone.receipt_target(b) for b in ({"action": "set_master", "game": "终末地", "path": "AutoEssence/AutoEssenceMenu"},
                                                   {"action": "set_config", "script": "MaaEnd", "path": "Task.IfProtocolSpace"},
                                                   {"action": "skip_today", "queue": "晚班"}, {"action": "unskip_today", "queue": "早班"}, {"action": "run_now", "queue": "早班"})], seen_t)),
              (([], [("skip_shutdown", True), ("set_stage", False)], True, modes.RECEIPTS_KEEP, "19"),
               (True, True, True, (T, "rkCjnh9nJkyU", "live"), SKIP, True),
               ([SKIP], "09-30 08:46", SAID, [SKIP], "09-30 08:46", SAID, True, [SKIP], False, None, True),
               ([g_t1[0]["sent"]] * 2, [T2, T2 + 1], [MENU, MODE], sorted(["at", "at_iso", "action", "ok", "text", "sent", "sent_iso", "ts", "target", "cmd_id"]),
                sorted(["at", "at_iso", "action", "ok", "text", "target", "cmd_id"]), [MENU, "MaaEnd:Task.IfProtocolSpace", "晚班", "早班", ""],
                [("set_config", T2, "MAA:Stage.Stage", "1762570800123-ab")])))
    finally: C.apply_command = REAL_APPLY


def _part_heartbeat_suite():
    """Heartbeat thread loop + COS heartbeat (key, headers, quota, failure/recovery, bye, loop)."""
    from ark_relay.features import phone
    from ark_relay.features.evidence import Cos

    def wait_for(pred, limit=5.0):
        end = time.monotonic() + limit
        while not pred() and time.monotonic() < end: time.sleep(0.005)

    sent, stop = [], {"v": False}; hb = phone.Heartbeat("t", tmpdir(), post=lambda p, t: sent.append(t)); hb._slice_s = 0.005
    th = threading.Thread(target=hb.loop, args=(lambda: stop["v"],), daemon=True); th.start(); wait_for(lambda: sent)
    f_hb = list(sent); sent.clear(); hb.watch(); time.sleep(0.06); no_dup = list(sent)
    hb._last = time.time() - phone.HB_KICK_GAP - 1; hb.watch(); wait_for(lambda: sent)
    kicked, cnt, iv0 = list(sent), hb.sent_today(), hb.interval(); hb.quota.add("state", phone.HB_FAST_UNTIL); iv1 = hb.interval()
    stop["v"] = True; th.join(5); direct = []; phone.Heartbeat("t", tmpdir(), post=lambda p, t: direct.append(t)).loop(lambda: True)
    bad = phone.Heartbeat("t", tmpdir(), post=lambda *_: (_ for _ in ()).throw(OSError("net")))
    check("纯ntfy心跳循环与bye", (f_hb, no_dup, kicked, cnt, iv0, iv1, th.is_alive(), sent[-1], bad.beat(), direct),
          (["hb"], [], ["hb"], 2, phone.HEARTBEAT_SEC, phone.HB_SLOW_SEC, False, "bye", False, ["hb", "bye"]))

    # 回归：ntfy 心跳/下线遇到网络超时（OSError/TimeoutError）时 INFO 只写原因不打 Traceback（避免误触部署冒烟退回），
    # 非网络编程异常仍打完整 Traceback 供冒烟捕获。
    fmt = logging.Formatter("%(levelname)s %(message)s")
    recs: list[str] = []
    class _FmtCap(logging.Handler):
        def emit(self, r):
            if r.levelno >= logging.INFO:
                recs.append(fmt.format(r))
    cap = _FmtCap()
    old_lvl = phone.log.level
    phone.log.setLevel(logging.INFO)
    phone.log.addHandler(cap)
    try:
        hb_to = phone.Heartbeat("t", tmpdir(), post=lambda *_: (_ for _ in ()).throw(TimeoutError("The read operation timed out")))
        hb_to.beat(); hb_to.bye()
        net_logs = list(recs)
        recs.clear()
        hb_bug = phone.Heartbeat("t", tmpdir(), post=lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))
        hb_bug.beat()
        bug_logs = list(recs)
    finally:
        phone.log.removeHandler(cap)
        phone.log.setLevel(old_lvl)
    check("ntfy心跳超时INFO无Traceback且保留原因，非网络异常仍留Traceback",
          (len(net_logs), any("Traceback" in s for s in net_logs),
           all("The read operation timed out" in s for s in net_logs),
           any("Traceback" in s and "RuntimeError: boom" in s for s in bug_logs)),
          (2, False, True, True))

    COS, net = Cos("AKIDtest", "secret", "ark-evidence-1", "ap-shanghai"), _Net(); fake_u = _use_net(net)
    def bodies(): return [json.loads(b) for _, _, b, _ in net.sent]
    def beater(post=None):
        return phone.Heartbeat(TOPIC, tmpdir(), cos=COS, post=(lambda p, t: post.append(t)) if post is not None else (lambda *_: (_ for _ in ()).throw(OSError("net"))))
    logs = _hook(phone.log, _Logs()); key = phone.hb_key(TOPIC)
    posted: list[str] = []; hb_c = beater(posted); t0 = int(time.time()); ok = hb_c.beat()
    url, _, body, h = net.sent[0]; b = json.loads(body)
    net.sent.clear(); r_nb = (beater().beat(), len(net.sent))
    net.sent.clear(); posted.clear(); full = beater(posted); full.quota.mark_full(); ok_f = full.beat(); ev1 = bodies()[0]["every"]
    full.quota.add("hb", phone.HB_SLOW_UNTIL); net.sent.clear(); full.beat(); ev2 = bodies()[0]["every"]
    net.sent.clear(); posted.clear(); logs.clear(); net.fail = urllib.error.URLError("网断了"); flaky = beater(posted)
    ok_fl = flaky.beat(); flaky.beat(); flaky.beat(); cos_ls = [m for m in logs.lines(logging.INFO) if "写进腾讯云存储" in m]
    net.fail = urllib.error.HTTPError(f"https://{COS.host}/{key}", 403, "F", None, None); r403 = flaky.cos_beat()
    net.fail = None; logs.clear(); r_rec = flaky.cos_beat(); infos, w_fl = logs.lines(logging.INFO), logs.warnings()
    order: list[str] = []; net.sent.clear(); stopper = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: order.append("ntfy:" + t), cos=COS)
    orig_u = net.urlopen; fake_u.request.urlopen = lambda req, timeout=None: (order.append("cos"), orig_u(req, timeout))[1]
    stopper.bye(); bye1 = bodies()[-1].get("bye"); fake_u.request.urlopen = orig_u; net.sent.clear(); beater().bye(); bye2 = bodies()[-1].get("bye")
    net.sent.clear(); posted.clear(); lp = beater(posted); lp._slice_s = 0.005; stop2 = {"v": False}
    th2 = threading.Thread(target=lp.loop, args=(lambda: stop2["v"],), daemon=True); th2.start(); wait_for(lambda: posted and len(net.sent) >= 1)
    s_init = (list(posted), len(net.sent)); lp.watch(); wait_for(lambda: len(net.sent) >= 2); s_w = (list(posted), len(net.sent))
    lp._cos_last = time.time() - phone.HB_COS_SEC - 1; wait_for(lambda: len(net.sent) >= 3); s_30 = (list(posted), len(net.sent) >= 3)
    lp.quota.mark_full(); nb = len(net.sent); lp.watch(); wait_for(lambda: len(net.sent) > nb); s_f = (list(posted), len(net.sent) > nb)
    stop2["v"] = True; th2.join(5); bye3 = bodies()[-1].get("bye")
    net.sent.clear(); posted.clear(); plain_hb = phone.Heartbeat(TOPIC, tmpdir(), post=lambda p, t: posted.append(t)); plain_hb.beat(); plain_hb.bye()
    check("COS心跳全路径",
          ((key, phone.hb_key("  TOPIC-ABC \n")),
           (ok, url, h.get("x-cos-acl"), h.get("cache-control"), h.get("authorization", "").startswith("q-sign-algorithm=sha1&q-ak=AKIDtest"),
            t0 <= b["at"] <= int(time.time()), b["every"], b["cos_every"], "bye" in b),
           r_nb, (ok_f, ev1, ev2), (ok_fl, len(cos_ls), "网断了" in cos_ls[0], r403, r_rec, [m.splitlines()[0].split("（")[0] for m in infos if "腾讯云" in m], w_fl, "网断了" in infos[-1]),
           (order, bye1, bye2), (s_init, s_w, s_30, s_f, th2.is_alive(), bye3), (posted, net.sent, plain_hb.cos_beat())),
          ((phone.state_key(TOPIC)[:-5] + ".hb.json", key),
           (True, f"https://{COS.host}/{key}", "public-read", "no-store", True, True, phone.HEARTBEAT_SEC, phone.HB_COS_SEC, False),
           (False, 1), (False, phone.HB_SLOW_SEC, phone.HB_CRAWL_SEC), (True, 1, True, False, True, ["心跳又写得进腾讯云了"], [], True),
           (["ntfy:bye", "cos"], True, True), ((["hb"], 1), (["hb"], 2), (["hb"], True), (["hb"], True), False, True), (["hb", "bye"], [], False)))


def _part_commands_gates():  # noqa: C901
    """README table parity, 4 write gates, FakeMas/BackendMas, queue skip/restore, TaskCreateIn, v5.7 & estop_kill."""
    ROOT = Path(__file__).resolve().parents[1]
    code, doc = (ROOT / "ark_relay" / "features" / "commands.py").read_text(encoding="utf-8"), (ROOT / "README.md").read_text(encoding="utf-8")
    allowed = {x.strip().strip('"') for m in re.finditer(r"^(REVERSIBLE|MUTATING) = \{([^}]*)\}", code, re.M | re.S) for x in m.group(2).split(",") if x.strip()}
    listed = set(re.findall(r"^\| `(\w+)` \|", doc, re.M))
    check("README命令表与白名单一致", (bool(allowed), allowed - listed, listed - allowed), (True, set(), set()))

    STATE, AUTOMAS = tmpdir(), tmpdir(); os.environ["ARK_STATE_DIR"], os.environ["ARK_AUTOMAS_DIR"] = str(STATE), str(AUTOMAS)
    from ark_relay.core import config as _config, mastercfg as masuser, texts, winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import commands, modes, okww_overlay, preupdate, redbutton

    SID, UID, EID = "59da8762-8fa7-4f2b-9c1e-000000000001", "b0c1d2e3-0000-0000-0000-000000000002", "6e7f8091-0000-0000-0000-000000000003"
    def sample():
        return {"order": [{"uid": SID, "type": "MaaConfig"}, {"uid": EID, "type": "MaaEndConfig"}],
                "data": {SID: {"Info": {"Name": "MAA"}, "users": {"order": [{"uid": UID, "type": "MaaUserConfig"}],
                               "data": {UID: {"Info": {"RunTimesLimit": 3}, "Stage": {"Stage": "AT-4", "StageMode": "Fixed", "MedicineNumb": 0}, "Task": {"Annihilation": "Close"}}}}},
                         EID: {"Info": {"Name": "MaaEnd"}, "Game": {"WaitTime": 60}}}}
    CFG, BAKS = AUTOMAS / "config" / masuser.SCRIPTS, STATE / "backups" / masuser.SCRIPTS
    saved_refusal, commands._stage_refusal = commands._stage_refusal, (lambda s: "")
    def reset_cfg(data=None):
        CFG.parent.mkdir(parents=True, exist_ok=True)
        for old in BAKS.glob(f"{masuser.SCRIPTS}.*.bak"): old.unlink()
        raw = json.dumps(sample() if data is None else data, ensure_ascii=False, indent=2); CFG.write_text(raw, encoding="utf-8"); return raw
    def cfg_raw(): return CFG.read_text(encoding="utf-8")
    def backups(): return sorted(BAKS.glob(f"{masuser.SCRIPTS}.*.bak")) + sorted(CFG.parent.glob(f"{masuser.SCRIPTS}.bak*"))
    def offline_mas(path, body=None, timeout=20): raise urllib.error.URLError(ConnectionRefusedError(61, "refused"))
    def with_mas(fake, fn):
        sv, commands._mas = commands._mas, fake
        try: return fn()
        finally: commands._mas = sv

    # Gate 1 & 2
    bad_acts = [(ok, "不在允许的清单里" in msg, bool(b) and isinstance(b, str) and b in msg)
                for b in ("format_disk", "poweroff_now", "", "SET_STAGE", "set stage", "run_now; rm -rf", "set_config2", None, 123)
                for ok, msg in [commands.apply_command({"action": b, "confirmed": True})]]
    commands._mas = offline_mas
    minimal = {"set_stage": {"value": ""}, "set_medicine": {"value": None}, "set_wait_time": {"value": None}, "set_config": {}, "set_master": {},
               "run_now": {}, "skip_today": {}, "unskip_today": {}, "debug_mode": {"off": True}, "alarm_hold": {"off": True}, "weekly_boss": {},
               "weekly_boss_plan": {"clear": True},
               "echo_farm": {"boss": 1, "until": "08:30"}, "echo_farm_stop": {}, "echo_farm_until": {"until": "21:00"},
               "skip_shutdown": {"off": True}, "tacet_shots": {"on": False}, "monthcard": {"game": "明日方舟", "left": 3}}
    mut_ref = []
    for act in sorted(commands.MUTATING):
        bf = reset_cfg(); ok, msg = commands.apply_command({"action": act, "value": "1-7", "queue": "早班", "script": "MAA", "path": "Info.Stage", "game": "MAA"})
        mut_ref.append((ok, "人工确认" in msg, act in msg, cfg_raw() == bf, backups()))
    reset_cfg()
    check("闸门1&2白名单/分支/确认",
          (all(x == (False, True, False) for x in bad_acts), commands.apply_command({"confirmed": True})[0],
           "不在允许的清单里" in commands.apply_command({"action": " set_stage "})[1],
           commands.ALLOWED == (commands.REVERSIBLE | commands.MUTATING), commands.REVERSIBLE & commands.MUTATING,
           sorted(minimal) == sorted(commands.ALLOWED),
           [a for a in sorted(commands.ALLOWED) if (reset_cfg(), commands.apply_command({"action": a, "confirmed": True, **minimal[a]})[1].startswith("未处理的动作"))[1]],
           all(x == (False, True, False, True, []) for x in mut_ref), commands.apply_command({"action": "skip_shutdown"})[0]),
          (True, False, False, True, set(), True, [], True, True))

    # Stage/medicine/wait + backend error + toggle_task + Gate 3 & 4
    before = reset_cfg(); ok_i, msg_i = commands._set_stage('AT-4","MedicineNumb":99'); ok_s, msg_s = commands._set_stage("to-5")
    st_ok = (ok_i, "不合法" in msg_i, ok_s, msg_s, cfg_raw() == before.replace('"Stage": "AT-4"', '"Stage": "TO-5"'),
             len(backups()), sorted(p.name for p in CFG.parent.iterdir()), backups()[0].read_text(encoding="utf-8") == before)
    reset_cfg(); noop_s = (commands._set_stage("AT-4"), backups())
    two = sample(); two["data"][SID]["users"]["order"].insert(0, {"uid": "off-uid", "type": "MaaUserConfig"})
    two["data"][SID]["users"]["data"]["off-uid"] = {"Info": {"Status": False}, "Stage": {"Stage": "1-7"}}
    reset_cfg(two); ok2, _ = commands._set_stage("CE-6"); doc2 = masuser.loads(cfg_raw())
    twin = sample(); twin["order"].append({"uid": "twin-sid", "type": "MaaConfig"}); twin["data"]["twin-sid"] = json.loads(json.dumps(twin["data"][SID]))
    btw = reset_cfg(twin); oktw, msgtw = commands._set_stage("CE-6"); CFG.unlink(); nof = commands._set_stage("1-7")[0]
    reset_cfg(); rng = (commands._set_medicine(0), commands._set_medicine(3), commands._set_wait_time(60)[0], commands._set_wait_time(600))
    err_bk = []
    for exc in (TimeoutError("timed out"), urllib.error.HTTPError("http://x", 500, "err", {}, None)):
        for fn in (lambda: commands._set_stage("CE-6"), lambda: commands._set_medicine(3), lambda: commands._set_wait_time(120)):
            b = reset_cfg(); ok, msg = with_mas(lambda p, body=None, timeout=20, e=exc: (_ for _ in ()).throw(e), fn)
            err_bk.append((ok, "调度程序没应答" in msg, cfg_raw() == b, backups()))
    bt = reset_cfg()
    check("关卡/理智药/等待/后端慢/toggle_task",
          ((all(bool(commands._STAGE_RE.match(g)) for g in ("TO-5", "CE-6", "1-7", "LS-6", "AT-4", "S4-1", "H8-4")),
            any(bool(commands._STAGE_RE.match(b)) for b in ("", "TO5", "TO-", "-5", "1-7-3", "TO-5 ", " TO-5", "ANNIHILATION-1", "1-7; rm -rf /", "剿灭-1", "TOOOO-5", 'AT-4","MedicineNumb":99'))),
           st_ok, noop_s, (ok2, doc2["data"][SID]["users"]["data"][UID]["Stage"]["Stage"], doc2["data"][SID]["users"]["data"]["off-uid"]["Stage"]["Stage"], oktw, "预期恰好 1 个" in msgtw, nof),
           (all(not commands._set_medicine(x)[0] and "不是整数" in commands._set_medicine(x)[1] for x in (None, "很多", "3.5", [3])),
            all(not commands._set_medicine(x)[0] for x in (-1, 1000, 99999, True, 3.5)),
            all(not commands._set_wait_time(x)[0] for x in (0, 30, 59, 601, "六十", True, 60.5)), "60" in commands._set_wait_time(59)[1]),
           rng, all(x == (False, True, True, []) for x in err_bk),
           commands.apply_command({"action": "toggle_task", "name": "自动战斗", "on": True, "confirmed": True}), cfg_raw() == bt),
          ((True, False), (False, True, True, "刷取关卡：AT-4 → TO-5", True, 1, [masuser.SCRIPTS], True),
           ((True, "已经是这个状态，无需改动"), []), (True, "CE-6", "1-7", False, True, False), (True, True, True, True),
           ((True, "已经是这个状态，无需改动"), (True, "理智药上限：0 个 → 3 个"), True, (True, "终末地启动后等待：60 秒 → 600 秒")),
           True, (False, texts.action_not_allowed("toggle_task")), True))

    before = reset_cfg()
    def add_k(r): d = json.loads(r); d["data"][SID]["Info"]["凭空造的"] = 1; return json.dumps(d, ensure_ascii=False, indent=2)
    def del_k(r): d = json.loads(r); del d["data"][EID]["Game"]["WaitTime"]; return json.dumps(d, ensure_ascii=False, indent=2)
    sr_res = [(ok, w in msg, cfg_raw() == before) for edit, exp, w in (
        (lambda r: r.replace('"Fixed"', '"Auto"'), 2, "和预期不符"),
        (lambda r: r.replace('"AT-4"', '"1-7"').replace('"MedicineNumb": 0', '"MedicineNumb": 99'), 1, "改动 2"),
        (add_k, 1, "新增 1"), (del_k, 0, "删除 1"), (lambda r: (_ for _ in ()).throw(ValueError("正则")), 1, "生成改动失败"), (lambda r: r[:-3], 1, "YAML 非法"))
        for ok, msg in [commands._safe_rewrite(CFG, edit, expect_changed=exp)]]
    CFG.write_text("{坏", encoding="utf-8"); oky, msgy = commands._safe_rewrite(CFG, lambda r: r, expect_changed=1)
    before = reset_cfg(); svw = commands.atomic_write_text; commands.atomic_write_text = lambda *a, **k: (_ for _ in ()).throw(OSError("满"))
    okw, msgw = commands._safe_rewrite(CFG, lambda r: r.replace('"Fixed"', '"Auto"'), expect_changed=1); commands.atomic_write_text = svw
    af, bf = commands._flatten({"x": [1, 2]}), commands._flatten({"x": [2, 1]})
    check("闸门3&4 diff/flatten/humanize",
          (all(x == (False, True, True) for x in sr_res), (oky, "不是合法 YAML" in msgy, okw, "原文件没动" in msgw, cfg_raw() == before),
           (commands._flatten({"a": {"b": 1}}), commands._flatten({"a": [10, 20]}), commands._flatten({"a": [{"b": True}]}), commands._flatten({}), commands._flatten({"a": None}),
            {k for k in af.keys() & bf.keys() if af[k] != bf[k]}),
           [commands._humanize(p, o, n) for p, o, n in ((f"/{SID}/Game/WaitTime", 60, 120), (f"/{SID}/Info/MedicineNumb", 0, 3), (f"/{SID}/Info/Stage", "AT-4", "TO-5"), ("/x/TimeEnabled", True, False), (f"/{SID}/Info/SomethingNew", 1, 2))],
           any(SID in commands._humanize(f"/{SID}/Info/{f}", 1, 2) for f in ("Stage", "MedicineNumb", "WaitTime", "Annihilation", "TimeEnabled", "Enabled", "RunTimesLimit", "StageMode"))),
          (True, (False, True, False, True, True), ({'/a/b': 1}, {'/a[0]': 10, '/a[1]': 20}, {'/a[0]/b': True}, {}, {'/a': None}, {'/x[0]', '/x[1]'}),
           ["终末地启动后等待：60 秒 → 120 秒", "理智药上限：0 个 → 3 个", "刷取关卡：AT-4 → TO-5", "队列定时：开 → 关", "SomethingNew：1 → 2"], False))

    # BackendMas + FakeQueueMas + dispatch/422
    MAAEND_SID = "3e5d0000-0000-0000-0000-0000000maaend"
    ALL_DAYS = list(commands.WEEKDAYS); TODAY = commands.WEEKDAYS[datetime.now(tz=SERVER_TZ).weekday()]
    NOT_TODAY = [d for d in ALL_DAYS if d != TODAY]; today = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    class FakeMas:
        def __init__(self, *, honour=True, refuse=None, stuck=False, ref422=False):
            self.calls, self.honour, self.refuse, self.stuck, self.ref422 = [], honour, refuse, stuck, ref422
            self.scripts = {SID: {"Info": {"Name": "MAA"}}, "s-okww": {"Info": {"Name": "OK-WW"}},
                            MAAEND_SID: {"Info": {"Name": "MaaEnd"}, "Game": {"WaitTime": 60, "Path": "D:/x"}, "Run": {"RunTimesLimit": 3}}}
            self.users = {SID: {UID: {"Info": {}, "Stage": {"Stage": "AT-4", "MedicineNumb": 0}}}}
            self.queues = {"queue-0001": {"Info": {"Name": "早班"}}}
            self.items = {"u1": {"Info": {"ScriptId": "s-endfield"}, "Schedule": {"Days": list(ALL_DAYS)}},
                          "u2": {"Info": {"ScriptId": SID}, "Schedule": {"Days": list(ALL_DAYS)}}, "u3": {"Info": {"ScriptId": "s-wuwa"}}}
            self.order, self.writes = ["u1", "u2", "u3"], []
        def _merge(self, dst, src):
            for k, v in src.items():
                if isinstance(v, dict) and isinstance(dst.get(k), dict): self._merge(dst[k], v)
                else: dst[k] = v
        def __call__(self, path, body=None, timeout=20):
            body = body or {}; self.calls.append((path, body))
            if self.refuse and path in ("/api/scripts/update", "/api/scripts/user/update"): return {"code": 500, "status": "error", "message": self.refuse}
            if path == "/api/scripts/get": return {"code": 200, "data": json.loads(json.dumps(self.scripts))}
            if path == "/api/scripts/user/get": return {"data": self.users.get(body["scriptId"], {})}
            if path == "/api/scripts/user/update":
                if self.honour: self._merge(self.users[body["scriptId"]][body["userId"]], body["data"])
                return {"code": 200, "status": "success"}
            if path == "/api/scripts/update":
                if self.honour: self._merge(self.scripts[body["scriptId"]], body["data"])
                return {"code": 200, "status": "success"}
            if path == "/api/queue/get": return {"data": self.queues}
            if path == "/api/queue/item/get": return {"index": [{"uid": u} for u in self.order], "data": json.loads(json.dumps(self.items))}
            if path in ("/api/queue/item/delete", "/api/queue/item/add", "/api/queue/item/order"): raise AssertionError(path)
            if path == "/api/queue/item/update":
                self.writes.append(body["data"])
                if not self.stuck:
                    for sec, val in body["data"].items(): self.items[body["queueItemId"]].setdefault(sec, {}).update(val)
                return {"status": "success"}
            if path == "/api/dispatch/start":
                if self.ref422: raise urllib.error.HTTPError(path, 422, "Unprocessable Entity", {}, None)
                return {"status": "success"}
            raise AssertionError(path)
        def wrote(self): return [c for c in self.calls if c[0] == "/api/scripts/user/update"]
        def script_writes(self): return [c for c in self.calls if c[0] == "/api/scripts/update"]
        def starts(self): return [c[1] for c in self.calls if c[0] == "/api/dispatch/start"]

    def sc(fk, **b): return with_mas(fk, lambda: commands._set_config(b))
    f1, f2, f3, f4 = FakeMas(), FakeMas(), FakeMas(), FakeMas()
    r_np, r_ns, r_eq, r_ok = sc(f1, script="MAA", path="Info.凭空", value=1), sc(f2, script="无", path="Info.Stage", value="1-7"), sc(f3, script="MAA", path="Info.Stage", value="AT-4"), sc(f4, script="maa", path="Info.Stage", value="1-7")
    before = reset_cfg(); b = FakeMas()
    b_leaf = FakeMas(); del b_leaf.scripts[MAAEND_SID]["Game"]["WaitTime"]
    b_nom = FakeMas(); del b_nom.scripts[MAAEND_SID]
    b_emp = FakeMas(); b_emp.scripts = {}
    ref_chk = []
    for fn in (lambda: commands._set_stage("TO-5"), lambda: commands._set_medicine(5), lambda: commands._set_wait_time(200)):
        bc = reset_cfg(); o1, m1 = with_mas(FakeMas(honour=False), fn); o2, m2 = with_mas(FakeMas(refuse="忙"), fn)
        ref_chk.append((o1, "写了但没生效" in m1, o2, "忙" in m2, cfg_raw() == bc, backups()))
    reset_cfg()
    check("BackendMas在线/离线/set_config/_dig/_nest",
          ((sc(FakeMas(), script="MAA")[0], sc(FakeMas(), script="MAA", path="Info.Stage")[1],
            (r_np[0], "已拒绝" in r_np[1] and "不会自己新建" in r_np[1], f1.wrote()), (r_ns[0], "找不到脚本" in r_ns[1], f2.wrote()),
            (r_eq[0], f3.wrote()), (r_ok, len(f4.wrote()), f4.wrote()[0][1]["data"]),
            (sc(FakeMas(honour=False), script="MAA", path="Info.Stage", value="1-7")[0], "配置被锁" in sc(FakeMas(refuse="配置被锁"), script="MAA", path="Info.Stage", value="1-7")[1])),
           (with_mas(b, lambda: commands._set_stage("to-5")), b.users[SID][UID]["Stage"]["Stage"], with_mas(FakeMas(), lambda: commands._set_stage("AT-4")),
            with_mas(b, lambda: commands._set_medicine(3)), with_mas(b, lambda: commands._set_wait_time(120)), b.scripts[MAAEND_SID]["Game"],
            with_mas(FakeMas(), lambda: commands._set_wait_time(60)), with_mas(b_leaf, lambda: commands._set_wait_time(120))[0], b_leaf.script_writes(),
            with_mas(b_nom, lambda: commands._set_wait_time(120))[0], with_mas(b_emp, lambda: commands._set_stage("TO-5"))[0]),
           all(x == (False, True, False, True, True, []) for x in ref_chk),
           (with_mas(offline_mas, lambda: commands._set_stage("TO-5")), len(backups()), with_mas(offline_mas, lambda: commands._set_wait_time(90)), masuser.loads(cfg_raw())["data"][EID]["Game"]["WaitTime"]),
           (commands._dig({"Info": {"Stage": "AT-4"}}, "Info.Stage"), all(_raises(lambda p=p: commands._dig({"Info": {"Stage": "AT-4"}}, p)) for p in ("Info.Nope", "Nope.Stage", "Info.Stage.More")),
            commands._nest("Task.IfFight", True), commands._nest("Stage", "1-7"))),
          ((False, "set_config 需要 value", (False, True, []), (False, True, []), (True, []), ((True, "maa 的 Info.Stage：'AT-4' → '1-7'"), 1, {"Stage": {"Stage": "1-7"}}), (False, True)),
           ((True, "刷取关卡：AT-4 → TO-5（调度程序已确认）"), "TO-5", (True, "已经是这个状态，无需改动"), (True, "理智药上限：0 个 → 3 个（调度程序已确认）"),
            (True, "终末地启动后等待：60 秒 → 120 秒（调度程序已确认）"), {"WaitTime": 120, "Path": "D:/x"}, (True, "已经是这个状态，无需改动"), False, [], False, False),
           True, ((True, "刷取关卡：AT-4 → TO-5"), 1, (True, "终末地启动后等待：60 秒 → 90 秒"), 90), ("AT-4", True, {"Task": {"IfFight": True}}, {"Stage": "1-7"})))

    KEY = f"skip_day:{today}"; StateStore(STATE).pop("queues", KEY)
    def skp(): return StateStore(STATE).get("queues", KEY)
    check("skip_today",
          (commands._skip_today("早班", "2020-01-01")[0], skp(), commands._skip_today("新队列")[0], skp(), commands._skip_today("晚班", today)[0], skp(),
           commands._skip_today("早班", today)[0], skp(), modes.unskip(STATE, None, "早班")[0], skp(), modes.unskip(STATE, None, "早班")[0], "晚班" in modes.unskip(STATE, None, "早班")[1]),
          (False, None, True, ["早班"], True, ["早班", "晚班"], True, ["早班", "晚班"], True, ["晚班"], False, True))
    StateStore(STATE).pop("queues", KEY)

    q = FakeMas(); rec = with_mas(q, lambda: commands.skip_script_in_queue("早班", "MAA"))
    q_s1 = ((rec["queueItemId"], rec["position"], rec["days"], rec["day"]), q.order, q.items["u2"]["Schedule"]["Days"], [list(w) for w in q.writes], q.items["u1"]["Schedule"]["Days"],
            with_mas(q, lambda: commands.skip_script_in_queue("早班", "MAA")), with_mas(q, lambda: commands.restore_script_in_queue(rec)), q.items["u2"]["Schedule"]["Days"],
            with_mas(q, lambda: commands.restore_script_in_queue(rec)), len(q.writes))
    q4 = FakeMas(); q4.items["u3"]["Info"]["ScriptId"] = "s-okww"; rec4 = with_mas(q4, lambda: commands.skip_script_in_queue("早班", "OK-WW"))
    q5 = FakeMas(); q5.items["u2"]["Schedule"]["Days"] = list(NOT_TODAY); q2 = FakeMas()
    warned = _Logs(); commands.log.addHandler(warned); q3 = FakeMas(stuck=True)
    try: with_mas(q3, lambda: commands.skip_script_in_queue("早班", "MAA")); raised = ""
    except RuntimeError as exc: raised = str(exc)
    q3.items["u2"]["Schedule"]["Days"] = list(NOT_TODAY); r_st = with_mas(q3, lambda: commands.restore_script_in_queue(rec))
    w_st = [lv for lv, m in warned.recs if "没能把 MAA 的运行日改回去" in m and "早班" in m]; warned.clear()
    r_leg = with_mas(FakeMas(), lambda: commands.restore_script_in_queue({"queue": "早班", "queueId": "queue-0001", "script": "MAA", "scriptId": SID, "position": 1, "day": "2026-10-10"}))
    w_leg = [lv for lv, m in warned.recs if "没有原来的运行日" in m and "丢掉" in m]; warned.clear()
    q6 = FakeMas(); q6.order.remove("u2"); r_gn = with_mas(q6, lambda: commands.restore_script_in_queue(rec))
    w_gn = [lv for lv, m in warned.recs if "找不到 MAA" in m]; commands.log.removeHandler(warned)
    check("skip/restore_script_in_queue",
          (q_s1, (rec4["days"], q4.items["u3"]["Schedule"]["Days"]),
           (with_mas(q5, lambda: commands.skip_script_in_queue("早班", "MAA")), q5.writes),
           (with_mas(q2, lambda: commands.skip_script_in_queue("早班", "OK-WW")), q2.writes),
           (TODAY in raised, r_st, w_st, r_leg, w_leg, r_gn, w_gn)),
          ((("u2", 1, ALL_DAYS, today), ["u1", "u2", "u3"], NOT_TODAY, [["Schedule"]], ALL_DAYS, None, True, ALL_DAYS, True, 2),
           (ALL_DAYS, NOT_TODAY), (None, []), (None, []), (True, False, [logging.WARNING], True, [logging.WARNING], False, [logging.WARNING])))

    f_run, f_no = FakeMas(), FakeMas()
    ok_r, msg_r = with_mas(f_run, lambda: commands.run_script("MAA")); ok_n, _ = with_mas(f_no, lambda: commands.run_script("终末地"))
    ok_q, msg_q = with_mas(f_run, lambda: commands._run_now("早班")); ok_nq, msg_nq = with_mas(f_run, lambda: commands._run_now("不存在"))
    ok_off, msg_off = with_mas(offline_mas, lambda: commands._run_now("早班"))
    r422 = [with_mas(FakeMas(ref422=True), fn) for fn in (lambda: commands.run_script("MAA"), lambda: commands._run_now("早班"))]
    sv_st, commands._set_stage = commands._set_stage, (lambda *a, **k: (_ for _ in ()).throw(RuntimeError("炸")))
    ok_ex, msg_ex = commands.apply_command({"action": "set_stage", "value": "1-7", "confirmed": True}); commands._set_stage = sv_st
    commands._stage_refusal = saved_refusal

    STAGE_V57 = ("Stage.Stage", "Stage.Stage_1", "Stage.Stage_2", "Stage.Stage_3"); api_calls: list = []
    with _patched((commands, "_stage_refusal", lambda s: f"「{s}」MAA 走不到，修改失败" if s == "YW-4" else ""),
                  (commands, "_user_item_via_api", lambda s, p, v: (api_calls.append((s, p, v)), ("", "1-7", v))[1])):
        v57_blk = [(api_calls.clear(), commands._set_config({"script": "MAA", "path": p, "value": "YW-4"}), list(api_calls))[1:] for p in STAGE_V57]
        v57_ok = [(api_calls.clear(), commands._set_config({"script": sn, "path": p, "value": v})[0], list(api_calls))[1:]
                  for sn, p, v in (("MAA", "Stage.Stage", "1-7"), ("MAA", "Stage.Stage_1", "-"), ("MAA", "Stage.Stage", "*"), ("MaaEnd", "Stage.Stage", "YW-4"))]

    seen_kills, quiesced = [], []
    def fake_term(names, *, tree=False, timeout=10.0):
        t = list(names)[0]; seen_kills.append((t, tree, timeout))
        if t == "MAA.exe": return False, "等待超时"
        if t == "Endfield.exe": raise OSError("access denied")
        return True, ""
    with _patched((winproc, "terminate_by_name", fake_term), (preupdate, "_okww_quiesce", lambda: quiesced.append(1))): redbutton._estop_kill()
    with _patched((_config, "IS_WINDOWS", True), (okww_overlay, "okww_running", lambda: False)):
        with mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.UNKNOWN, [])): al_u = redbutton._estop_alive()
        with mock.patch.object(winproc, "snapshot", lambda: (winproc.ProcState.ALIVE, [_proc(10, "EpicGames.exe"), _proc(20, "client-win64-shipping.exe")])): al_ok = redbutton._estop_alive()
    check("dispatch/422/v5.7/estop_kill",
          ((ok_r, "单独开跑" in msg_r, f_run.starts(), [_task_create_in_problems(s) for s in f_run.starts()], bool(_task_create_in_problems({"taskId": SID, "mode": "AutoProxy"})),
            (ok_n, f_no.starts()), (ok_q, "已开始跑" in msg_q), (ok_nq, "早班" in msg_nq), (ok_off, "取不到队列列表" in msg_off),
            all(not o and commands.START_SHAPE_REFUSED in m and "Unprocessable" not in m and "HTTP Error" not in m for o, m in r422),
            texts.plain(commands.START_SHAPE_REFUSED), commands.START_SHAPE_REFUSED in with_mas(offline_mas, lambda: commands.run_script("MAA"))[1],
            _raises(commands.dispatch_body), _raises(lambda: commands.dispatch_body(script_id="a", queue_id="b")), ok_ex, "执行出错" in msg_ex),
           all(p in commands._STAGE_PATHS for p in ("Info.Stage", "Info.Stage_1", "Info.Stage_2", "Info.Stage_3", *STAGE_V57)),
           all(not o and "MAA 走不到" in m and c == [] for (o, m), c in v57_blk),
           [(o, len(c)) for o, c in v57_ok],
           ([c[0] for c in seen_kills], all(tr is True and t > 0 for _, tr, t in seen_kills), quiesced, al_u, al_ok)),
          ((True, True, [{"mode": "AutoProxy", "tasks": {"0": {"uid": "-", "children": {"0": {"uid": SID}}}}}, {"mode": "AutoProxy", "tasks": {"0": {"uid": "queue-0001"}}}], [[], []], True,
            (False, []), (True, True), (False, True), (False, True), True, [], False, True, True, False, True),
           True, True, [(True, 1)] * 4, (list(redbutton._ESTOP_EXES), True, [1], ["读不到正在运行的程序列表"], ["Client-Win64-Shipping.exe"])))


def _part_resources_and_snapshot():  # noqa: C901
    """Skland session/multi-role/concurrency, today() ledger rules, snapshot shutdown/degradation, winproc runtime."""
    from ark_relay.core import skland, texts, winproc
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch, phone, redbutton, resources, snapshot

    calls = {"login": 0}
    def bindings(ef_uid, roles, **extra):
        return lambda c: [{"appCode": "endfield", "bindingList": [{"uid": ef_uid, **extra, "roles": [{"roleId": r, "serverId": s} for r, s in roles]}]},
                          {"appCode": "arknights", "bindingList": [{"uid": "19237299", **extra}]}]
    _REAL = (skland.get_did, skland.login, skland.refresh, skland.bindings); Tok = types.SimpleNamespace(skland_token="sk-token")
    skland.get_did, skland.refresh = (lambda: "Bdev"), (lambda c: c)
    skland.login = lambda token, did="": (calls.__setitem__("login", calls["login"] + 1), types.SimpleNamespace(cred="c1", token="t1"))[1]
    skland.bindings = bindings("247481631", [("1234567890", "1")], channelMasterId="1")
    try:
        no_tok = resources.skland_session(types.SimpleNamespace(skland_token=""))
        resources._session["sk"] = None; s1 = resources.skland_session(Tok); resources.skland_session(Tok); c1 = calls["login"]
        resources._session["sk"] = None; skland.refresh = lambda c: (_ for _ in ()).throw(RuntimeError("HTTP Error 401"))
        s_err, s_none = resources.skland_session(Tok), resources._session["sk"]; skland.refresh = lambda c: c
        sv_r, sv_b = skland.endfield_role, skland.bindings
        skland.bindings, skland.endfield_role = (lambda c: []), (lambda c: (_ for _ in ()).throw(TimeoutError("timed out")))
        resources._session["sk"] = None; resources._session.pop("ef_retry_at", None); no1 = "efRole" in resources.skland_session(Tok)
        skland.endfield_role = lambda c: ("999", "1"); no2 = "efRole" in resources.skland_session(Tok)
        resources._session["ef_retry_at"] = 0; got_r = resources.skland_session(Tok).get("efRole")
        skland.endfield_role, skland.bindings = sv_r, sv_b; resources._session["sk"] = None

        grp = _Notifier(); takes = inspect.signature(errwatch.ErrorKindAlert.__init__).parameters
        hw = errwatch.ErrorKindAlert(grp, lambda: False, tmpdir(), **{k: v for k, v in {"known": {}, "pace": 0}.items() if k in takes})
        logging.getLogger(errwatch.ARK).addHandler(hw); skland.bindings = bindings("1", [("1001", "1"), ("2002", "2")])
        resources._session["sk"] = None; got_m = resources.skland_session(Tok); t0 = time.monotonic()
        while not grp.sent and time.monotonic() - t0 < 3: time.sleep(0.02)
        time.sleep(0.1); logging.getLogger(errwatch.ARK).removeHandler(hw); hw.close()
        MULTI = getattr(texts, "SKLAND_MULTI_ROLE", "⚠️ 森空岛给了不止一个终末地角色，没有读")

        skland.bindings = bindings("1", [("1001", "1")]); sv_card = getattr(skland, "endfield_card", None)
        skland.endfield_card = lambda c, r, s: (time.sleep(0.08), {"detail": {"dungeon": {"curStamina": 1, "maxStamina": 360, "maxTs": 2}}})[1]
        resources._session["sk"] = None; seen_half, done = [], threading.Event()
        def watch():
            end = time.monotonic() + 2.0
            while not done.is_set() and time.monotonic() < end:
                p = resources.probe()
                if p.get("at") and "dungeon" not in p and "错误" not in p: seen_half.append(p)
                time.sleep(0.002)
        wt = threading.Thread(target=watch); ws = [threading.Thread(target=resources.skland_session, args=(Tok,)) for _ in range(2)]
        wt.start()
        for t in ws: t.start()
        for t in ws: t.join()
        done.set(); wt.join()
        if sv_card is not None: skland.endfield_card = sv_card
        check("森空岛会话/重试/多角色/并发probe",
              (no_tok, s1, c1, s_err.get("错误", "").startswith("RuntimeError: HTTP Error 401"), s_none, (no1, no2, got_r),
               ("efRole" in got_m, got_m.get("uid"), [(t, a) for t, _, a in grp.sent],
                "森空岛这次给了 2 个终末地角色（角色编号 1001、2002）" in grp.sent[0][1], "服务器" in grp.sent[0][1],
                [texts.plain(b) for _, b, _ in grp.sent], issubclass(getattr(skland, "SklandMultiRole", RuntimeError), skland.SklandError)),
               seen_half[:1], "dungeon" in resources.probe()),
              ({"错误": "没配森空岛 token"}, {"cred": "c1", "token": "t1", "dId": "Bdev", "uid": "19237299", "efRole": "1234567890", "efServer": "1"},
               1, True, None, (False, False, "999"), (False, "19237299", [(MULTI, True)], True, False, [[]], True), [], True))
    finally: skland.get_did, skland.login, skland.refresh, skland.bindings = _REAL

    def ledger(*rows): return types.SimpleNamespace(read_ledger=lambda day: list(rows))
    St = ledger({"run_id": "a", "script": "MAA", "ok": True}, {"run_id": "b", "script": "OK-WW", "ok": False}, {"run_id": "c", "script": "MaaEnd", "ok": True})
    LEDGERS, real_dir = fx_dir(Path(__file__), "fixtures") / "phone-ledgers", tmpdir()
    for f in LEDGERS.glob("ledger-*.jsonl"): shutil.copy(f, real_dir / f.name)
    day06 = [json.loads(x) for x in (LEDGERS / "ledger-2026-10-06.jsonl").read_text(encoding="utf-8").splitlines()]
    r06, r07 = resources.today(State(real_dir), "2026-10-06"), resources.today(State(real_dir), "2026-10-07")
    bad = dict(day06[1], run_id="2026-10-06/wuwa/OK-WW-12-00-00", started="2026-10-06T12:00:00+08:00", ok=False, failed_tasks=["每日任务"])
    (real_dir / "ledger-2026-10-06.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in [*day06, bad]), encoding="utf-8")
    f_real = resources.today(State(real_dir), "2026-10-06")["失败"]
    (real_dir / "test-windows.json").write_text(json.dumps([{"since": "2026-10-06T11:55:00+08:00", "until": "2026-10-06T12:30:00+08:00", "what": "OK-WW"}]), encoding="utf-8")
    g_r = _Logs(logging.WARNING); resources.log.addHandler(g_r); getattr(resources, "_last_error", {}).clear()
    StB = types.SimpleNamespace(read_ledger=lambda d: (_ for _ in ()).throw(OSError("locked")))
    g1 = resources.today(StB, "2026-10-10"); c_1 = len(g_r.recs); resources.today(StB, "2026-10-10"); c_2 = len(g_r.recs)
    resources.today(St, "2026-09-15"); resources.today(StB, "2026-10-10"); c_3 = len(g_r.recs); resources.log.removeHandler(g_r)
    check("today计数/真实账本/不可读去重",
          (resources.today(St, "2026-09-15"),
           resources.today(ledger({"run_id": "a", "script": "OK-WW", "ok": False, "raw": {"okww_error": "x"}},
                                  {"run_id": "b", "script": "OK-WW", "ok": True, "raw": {"manual_stop": "09:46 停一切"}},
                                  {"run_id": "c", "script": "MaaEnd", "ok": False, "raw": {"manual_stop": "09:46 停一切"}}), "2026-09-30"),
           r06, r07, f_real, resources.today(State(real_dir), "2026-10-06")["失败"], (g1.get("失败"), "错误" in g1, c_1, c_2, c_3)),
          ({"跑了": 3, "失败": 1, "最近": "MaaEnd"}, {"跑了": 3, "失败": 1, "最近": "MaaEnd"},
           {"跑了": 5, "失败": 0, "最近": "MAA"}, {"跑了": 5, "失败": 0, "最近": "MAA"}, 1, 0, (None, True, 1, 1, 2)))

    # snapshot shutdown gating + _queues + _mas + mutex + _runtime winproc
    grab = _Logs(); snapshot.log.addHandler(grab); snapshot.log.propagate = False; scalls: list[str] = []
    def fake_sec(lbl): return lambda out: (scalls.append(lbl), out.__setitem__(lbl, "ok"))[0]
    def sread(): scalls.clear(); grab.clear(); return snapshot.read()
    saved = (snapshot._mas, snapshot._queues, snapshot._okww, snapshot._runtime, errwatch.relay_shutdown_issued, errwatch.os_shutdown)
    try:
        errwatch.os_shutdown = errwatch.relay_shutdown_issued = lambda: False
        snapshot._mas, snapshot._queues, snapshot._okww, snapshot._runtime = map(fake_sec, ("_mas", "_queues", "_okww", "_runtime"))
        sread(); c_n, w_n = list(scalls), grab.warnings()
        errwatch.relay_shutdown_issued = lambda: True; o_rs = sread(); c_rs, w_rs = list(scalls), grab.warnings()
        errwatch.relay_shutdown_issued, errwatch.os_shutdown = (lambda: False), (lambda: True); sread(); c_os, w_os = list(scalls), grab.warnings()
        errwatch.os_shutdown = lambda: False; errwatch.mark_stopping()
        try:
            sread(); c_st = list(scalls); snapshot._mas = lambda out: (_ for _ in ()).throw(ConnectionRefusedError("x")); sread(); w_st = len(grab.warnings())
        finally: errwatch.clear_stopping()
        sd_f = {"down": False}; errwatch.os_shutdown = lambda: sd_f["down"]
        snapshot._mas = lambda out: (sd_f.__setitem__("down", True), (_ for _ in ()).throw(ConnectionRefusedError("gone")))
        o_m = sread(); w_m = grab.warnings(); sd_f["down"] = False
        snapshot._mas = lambda out: (_ for _ in ()).throw(ConnectionRefusedError("x")); sread(); w_u = len(grab.warnings())
        snapshot._runtime = lambda out: (scalls.append("_runtime"), out.update({"ark-relay": "RUNNING", "程序": {"MAA": True}}))[0]
        scalls.clear(); grab.clear()
        st_p = phone.state_payload(types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()), okww_dir=str(tmpdir())), tmpdir())
        c_p, w_p = list(scalls), grab.warnings(); scalls.clear(); snapshot.read(); c_fl = list(scalls)
        check("snapshot关机/停服/发布",
              ((c_n, w_n), (c_rs, w_rs, all(k not in o_rs for k in ("_mas", "_queues")), "_okww" in o_rs and "_runtime" in o_rs),
               (c_os, w_os), (c_st, w_st), (w_m, "_MAS错误" in o_m), w_u,
               (c_p, w_p, (st_p.get("run") or {}).get("服务"), (st_p.get("run") or {}).get("在跑的"),
                ((st_p.get("run") or {}).get("当前") or {}).get("script"), c_fl)),
              ((["_mas", "_queues", "_okww", "_runtime"], []), (["_okww", "_runtime"], [], True, True), (["_okww", "_runtime"], []),
               (["_mas", "_queues", "_okww", "_runtime"], 1), ([], True), 1,
               (["_runtime"], [], "RUNNING", ["MAA"], "MAA", ["_queues", "_okww", "_runtime"])))
    finally:
        (snapshot._mas, snapshot._queues, snapshot._okww, snapshot._runtime, errwatch.relay_shutdown_issued, errwatch.os_shutdown) = saved
        snapshot.log.removeHandler(grab)

    item_err = {"exc": None}; qinfo = {"q1": {"Info": {"Name": "早班", "TimeEnabled": True, "StartUpEnabled": False}}}
    def qpost(path, body=None, timeout=15):
        if path == "/api/scripts/get": return {"data": {"s1": {"Info": {"Name": "MAA"}}}}
        if path == "/api/queue/get": return {"data": qinfo}
        if item_err["exc"] is not None: raise item_err["exc"]
        return {"data": {"i1": {"Info": {"ScriptId": "s1"}}}}
    g2 = _Logs(logging.DEBUG); snapshot.log.addHandler(g2); getattr(snapshot, "_last_error", {}).clear()
    with _patched((snapshot, "_post", qpost), (errwatch, "relay_shutdown_issued", lambda: False), (errwatch, "os_shutdown", lambda: False)):
        def qrun(exc): item_err["exc"] = exc; o = {}; snapshot._queues(o); return o["队列"]["早班"]
        e500 = urllib.error.HTTPError("u", 500, "boom", {}, None)
        q1 = qrun(e500); wq1 = len(g2.warnings()); qrun(e500); wq2 = len(g2.warnings()); qok = qrun(None); qrun(e500); wq3 = len(g2.warnings())
        r_ref = _raises(lambda: qrun(urllib.error.URLError(ConnectionRefusedError(61, "refused"))))
        mv57 = {md: (qinfo["q1"].__setitem__("Info", {"Name": "早班", "TimeEnabled": True, "StartUpMode": md}), qrun(None)["开机跑"])[1] for md in ("Never", "Always", "DailyFirst")}
    snapshot.log.removeHandler(g2)
    def upost(path, body=None, timeout=15):
        if path == "/api/scripts/get": return {"data": {"s1": {"Info": {"Name": "MAA"}}, "s2": {"Info": {"Name": "MaaEnd"}}, "s3": {"Info": {"Name": "OK-WW"}}}}
        if path == "/api/scripts/user/get" and body["scriptId"] == "s2": raise TimeoutError("timed out")
        if path == "/api/scripts/user/get" and body["scriptId"] == "s3": raise urllib.error.URLError("refused")
        return {"data": {"u1": {"Info": {}, "Stage": {"Stage": "1-7"}, "Task": {}}}}
    om = {}
    with mock.patch.object(snapshot, "_post", upost): snapshot._mas(om)
    rdir = Path(__file__).resolve().parents[1]
    def mutex(p): m = re.search(r'^MUTEX = "([^"]+)"', p.read_text(encoding="utf-8"), re.M); return m and m.group(1).replace("\\\\", "\\")
    sv_c = dict(snapshot._okww_alive)
    try:
        def wprocs(st, rows, fn):
            snapshot._okww_alive.update(at=None, alive=None)
            with _patched((snapshot, "_relay_state", lambda: "RUNNING"), (winproc, "snapshot", lambda: (st, rows)), (redbutton, "_okww_python_alive", lambda: False)): return fn()
        def rt(*rows): o = {}; wprocs(winproc.ProcState.ALIVE, list(rows), lambda: snapshot._runtime(o)); return o["程序"]
        p1 = rt(_proc(100, "auto-mas.exe"), _proc(200, "client-win64-shipping.exe"), _proc(201, "WUTHERING WAVES.EXE"), _proc(300, "FakeMAA.exe"))
        p2, p3 = rt(_proc(1, "auto-mas.exe"), _proc(2, "maa.exe")), rt(_proc(5, "Endfield.exe"))
        o4 = {}; r4, g4 = wprocs(winproc.ProcState.UNKNOWN, [], lambda: (_raises(lambda: snapshot._runtime(o4)), snapshot.read_runtime()))
        with snapshot.no_process_query():
            with snapshot.no_process_query(): n1 = getattr(snapshot._no_query, "on", False)
            n2 = getattr(snapshot._no_query, "on", False)
        n3 = getattr(snapshot._no_query, "on", False)
    finally: snapshot._okww_alive.clear(); snapshot._okww_alive.update(sv_c)
    check("_queues/_mas/mutex/_runtime",
          ((q1["脚本"], "脚本读不到" in q1, wq1, wq2, qok["脚本"], "脚本读不到" in qok, wq3, r_ref, mv57),
           ((om.get("MAA") or {}).get("关卡"), om.get("MaaEnd"), sorted(om.get("OK-WW(MAS侧)") or {}),
            (snapshot._MAIN_LOCK_NAME, mutex(rdir / "app_main.py"), mutex(rdir.parent / "packaging" / "watchdog" / "ark_watchdog.py"))),
           ((p1["AUTO-MAS"], p1["Client-Win64-Shipping"], p1["Wuthering Waves"], p1["MAA"]),
            (p2["AUTO-MAS"], p2["MAA"], p3["Endfield"]), (r4, "程序" in o4, "_运行时错误" in g4, "程序" in g4), (n1, n2, n3))),
          (([], True, 1, 1, ["MAA"], False, 2, True, {"Never": False, "Always": True, "DailyFirst": True}),
           ("1-7", {"用户读不到": "TimeoutError: timed out"}, ["用户读不到"], (snapshot._MAIN_LOCK_NAME,) * 3),
           ((True, True, True, False), (True, True, True), (True, False, True, False), (True, True, False))))


def _part_inbox_and_cli():  # noqa: C901
    """Inbox polling/COS-only/collect routing, channel_down, CLI commands, cmd_test, payload_roundtrip, test_windows."""
    os.environ.update(ARK_STATE_DIR=str(tmpdir()), ARK_HISTORY_DIR=str(tmpdir()), SERVERCHAN_KEY="", WECOM_CORPID="")
    from ark_relay import __main__ as cli
    from ark_relay.core import collector, ledger as core_ledger, notify, texts
    from ark_relay.core.config import Config, RunRecord, SERVER_TZ
    from ark_relay.core.notify import Notifier, route_of
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import banners as _bn, collect_retry, errwatch, phone as inbox

    class FakeInbox(inbox.Inbox):
        payload = None
        def _fetch_or_none(self): return self.payload
    def box(pl): b = FakeInbox(tmpdir()); b.payload = pl; return b
    def poll(b, **pl): b.payload = pl; return b.poll()

    b = box({"version": 5, "name": "第一批", "commands": []}); v1, m1 = b.poll()
    v5, m5 = poll(b, version=5, name="同", commands=[]); v4, m4 = poll(b, version=4, name="旧", commands=[]); v6, _ = poll(b, version=6, name="二", commands=[])
    bnf = box({"version": 9, "commands": []}); bnf.poll(); ok_f1 = bnf.last_fetch_ok; bnf.payload = None; vnf, mnf = bnf.poll()
    bbad = box({"version": "坏", "commands": []}); bcr = box({"version": 11, "name": "炸", "commands": [{"action": "queue"}]})
    bcr._apply = lambda c: (_ for _ in ()).throw(OSError("盘满了")); _, mcr = bcr.poll()
    dst = tmpdir(); poll(FakeInbox(dst), version=21, commands=[])
    _, mnote = box({"version": 31, "name": "改基质地点", "note": "换成清波寨", "commands": []}).poll()
    _, mna = box({"version": 41, "commands": [{"action": "queue", "name": "早班", "enabled": True}, {"action": "sanity_plan", "tab": "x"}]}).poll()
    dm = tmpdir(); mf = dm / "automas" / "data" / "sid1" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"; mf.parent.mkdir(parents=True)
    mf.write_text(json.dumps({"instances": [{"tasks": [{"taskName": "T", "optionValues": {"O": {"type": "switch", "value": False}}}]}]}), encoding="utf-8")
    bfm = mf.read_text(encoding="utf-8"); _, mmo = poll(FakeInbox(dm / "state", automas_dir=dm / "automas"), version=43, commands=[{"action": "maaend_option", "task": "T", "option": "O", "value": "false"}])
    fcalls: list = []; old_url = "https://raw.githubusercontent.com/herclyon1/maa/main/inbox/todo.json"
    real_f = inbox._fetch; inbox._fetch = lambda u="", *a, **k: (fcalls.append(u), None if "todo.json" in u else {"version": 5})[1]
    try:
        ib = inbox.Inbox(tmpdir(), old_url); r_no_ov = (ib._fetch_or_none(), len(fcalls), ib.url, hasattr(inbox, "DEFAULT_URL"))
    finally: inbox._fetch = real_f
    check("Inbox核心行为与maaend_option移除",
          ((v1, "第一批" in m1[0], (v5, m5), (v4, m4), v6), (ok_f1, bnf.last_fetch_ok, vnf, mnf),
           (bbad.poll(), poll(bbad, version=3, commands="非"), bbad.applied_version),
           (bcr.applied_version, any("应用中途出错" in m for m in mcr), any("不会再执行一遍" in m for m in mcr)),
           (FakeInbox(dst).applied_version, StateStore(dst, read_only=True).get("queues", "inbox_version")),
           "换成清波寨" in "\n".join(mnote) and "改基质地点" in mnote[0],
           "✗ 队列：找不到 AUTO-MAS 目录" in "\n".join(mna) and "✗ 理智方案：找不到 AUTO-MAS 目录" in "\n".join(mna),
           (any(m.startswith("✗ maaend_option") for m in mmo), mf.read_text(encoding="utf-8") == bfm, (Path(inbox.__file__).parent / "maaend.py").exists()),
           r_no_ov),
          ((5, True, (5, []), (5, []), 6), (True, False, 9, []), ((0, []), (0, []), 0), (11, True, True), (21, "21"),
           True, True, (True, True, False), (None, 1, old_url, False)))

    # COS retry/404/signed GET + _make_collect routing
    il = _Logs(logging.DEBUG); inbox._log_inbox.addHandler(il); old_lvl = inbox._log_inbox.level; inbox._log_inbox.setLevel(logging.DEBUG)
    ans: list = []; ccalls: list = []
    def fake_cos_once(cos, timeout=20, errors=None):
        ccalls.append("cos"); g = ans.pop(0) if ans else None
        if g == 404: inbox._cos_probe_state.not_found = True; g = None
        if g is None and errors is not None: errors.append("cos: timed out")
        return g
    sv_i = (inbox._fetch_cos_once, inbox._cos_client, inbox.time.sleep)
    inbox._fetch_cos_once, inbox._cos_client, inbox.time.sleep = fake_cos_once, (lambda: _FakeInboxCos()), (lambda s: None)
    try:
        ans[:] = [None, {"version": 7, "commands": []}]; il.clear()
        r_r2 = ((inbox._fetch() or {}).get("version"), il.warnings(), [m.splitlines()[0] for m in il.infos("待办文件前")])
        ans[:] = []; ccalls.clear(); il.clear(); r_f = (inbox._fetch(), set(ccalls), len(ccalls), any("待办文件连不上腾讯云存储（试了 3 轮）" in m and "cos: timed out" in m for m in il.warnings()))
        ans[:] = [{"version": 8, "commands": []}]; il.clear(); inbox._fetch(); w_ok = il.warnings()
        ans[:] = [404]; ccalls.clear(); il.clear(); r_404 = (inbox._fetch(), len(ccalls), il.warnings())
        ans[:] = [{"version": 12, "commands": []}]; ccalls.clear(); r_12 = ((inbox._fetch(old_url) or {}).get("version"), list(ccalls))
        inbox._cos_client = lambda: None; il.clear(); r_nc = (inbox._fetch(), any("没配腾讯云存储" in m for m in il.warnings()))
    finally: inbox._fetch_cos_once, inbox._cos_client, inbox.time.sleep = sv_i
    sv_env = {k: os.environ.pop(k) for k in ("COS_SECRET_ID", "COS_SECRET_KEY", "COS_BUCKET", "COS_REGION") if k in os.environ}
    try: r_env = inbox._cos_client()
    finally: os.environ.update(sv_env)
    seen_u: list = []; real_u = inbox.urllib.request.urlopen
    try:
        inbox.urllib.request.urlopen = lambda req, timeout=None: (seen_u.append((req.full_url, req.get_header("Authorization"))), _R2(json.dumps({"version": 2026100701, "commands": []}).encode()))[1]
        v_cos = (inbox._fetch_cos_once(_FakeInboxCos()) or {}).get("version")
        errs4: list = []; il.clear()
        inbox.urllib.request.urlopen = lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 404, "NF", {}, None))
        r404 = inbox._fetch_cos_once(_FakeInboxCos(), errors=errs4)
    finally: inbox.urllib.request.urlopen = real_u
    w_404 = il.warnings(); inbox._log_inbox.removeHandler(il); inbox._log_inbox.setLevel(old_lvl)

    _stub_win32(*_SVC); import boot_stages
    def collected(pl, lines):
        bx = box(pl); bx._apply = (lambda c: (_ for _ in ()).throw(OSError("满"))) if lines is None else (lambda c: list(lines))
        n3 = Notes3(); boot_stages._make_collect(bx, types.SimpleNamespace(scripts_running=lambda: False), n3, logging.getLogger("ark.test_phone"), [False])("boot")
        return n3.sent[0]
    OK_L, FAIL_L = "✅ 🔧 调试模式已开启", "✗ set_stage: 「YW-4」MAA 走不到，修改失败"
    t1, _, a1 = collected({"version": 1, "name": "调试模式", "commands": [{}]}, [OK_L])
    t2, _, a2 = collected({"version": 2, "name": "空", "commands": []}, [])
    t3, b3, a3 = collected({"version": 3, "name": "改关卡", "commands": [{}, {}]}, [OK_L, FAIL_L])
    _, b4, a4 = collected({"version": 4, "name": "炸", "commands": [{}]}, None)
    check("COS门/签名GET/collect路由",
          (r_r2, r_f, w_ok, r_404, r_12, r_nc, r_env,
           [n for n in ("DEFAULT_URL", "GITHUB_FALLBACK_ENV", "_alternates", "_fetch_once", "_netloc") if hasattr(inbox, n)],
           (v_cos, seen_u[0], r404, len(errs4) == 1 and errs4[0].startswith("cos:"), w_404),
           ((t1, route_of(t1, alert=a1)), route_of(t2, alert=a2), (t3, route_of(t3, alert=a3), FAIL_L in b3),
            (route_of("⚙️ 配置已更新：x", alert=a4), "应用中途出错" in b4), route_of("⚙️ 配置已更新：x"), route_of("⚙️ 配置已更新：x", alert=True))),
          ((7, [], ["待办文件前 1 轮没取到，第 2 轮取到了"]), (None, {"cos"}, 3, True), [], (None, 1, []), (12, ["cos"]), (None, True), None, [],
           (2026100701, ("https://bucket.cos.ap-shanghai.myqcloud.com/relay/queue/config.json", "sig GET relay/queue/config.json"), None, True, []),
           (("⚙️ 配置已更新：调试模式", "log"), "log", (f"{texts.CONFIG_FAILED}：改关卡", "group", True), ("group", True), "log", "group")))

    # channel_down + CLI + cmd_test + payload_roundtrip + test_windows
    clines, csent = [], []
    class _CL(logging.Handler):
        def emit(self, r): clines.append((r.getMessage(), getattr(r, errwatch.PUSHED, False)))
    ch_h = _CL(); notify.log.addHandler(ch_h)
    class Cap(Notifier):
        def _fan_out(self, title, body, *, order=None, stop_on_first=False): csent.append(title); return list(self.took), {}
    n = Cap(Config()); n.took = ["Server酱"]; n._announce_outage({"企业微信": "60020 ip1"}, ["Server酱"]); n._announce_outage({"企业微信": "60020 ip2"}, ["Server酱"])
    n2 = Cap(Config()); n2.took = ["Server酱"]; n2._announce_outage({"企业微信": "60020 ip1"}, ["Server酱"]); c_cnt, c_last = len(csent), csent[-1]
    clines.clear(); n._announce_outage({"企业微信机器人": "boom"}, ["Server酱"]); l1 = list(clines)
    clines.clear(); n.took = ["企业微信机器人"]; n._announce_outage({"Server酱": "boom"}, ["企业微信机器人"]); l2 = list(clines)
    notify.log.removeHandler(ch_h)

    cfg_c = types.SimpleNamespace(state_dir=tmpdir() / "state", maaend_dir=None, maa_dir=None, okww_dir=None, history_dir=None, skland_token=""); cfg_c.state_dir.mkdir(parents=True)
    rc_ev = cli.cmd_evidence(cfg_c, "MaaEnd", "", hours=2)
    try: cli.cmd_evidence(cfg_c, "MaaEnd", "2026-09-11/endfield/MaaEnd-06-17-17"); no_run = "accepted"
    except SystemExit as exc: no_run = str(exc)
    rcalls: list = []
    with _patched((cli, "_build_local_engine", lambda c: types.SimpleNamespace()), (collect_retry, "maybe_run", lambda e, day=None: rcalls.append(day) or False)):
        rc_cr = cli.cmd_collect_retry(cfg_c, "2026-09-11")
    def fake_collect(now, *, skland_token="", failed=None, notes=None, trace=None, **_):
        bn = _bn.Banner("鸣潮", "身赴三途", ("景燃",), datetime(2026, 9, 10, 10, 0), datetime.now().replace(microsecond=0) + timedelta(days=10))
        trace.ends |= _bn._stamps(bn.end); trace.src("鸣潮", "当期", "库街区", "身赴三途 景燃"); trace.checks.append("鸣潮：库街区=游戏公告 ✓")
        trace.problems.append("鸣潮｜版本资讯｜B 站｜BiliFeedProblem: page 1 listed nothing"); notes["明日方舟"] = "09-18 03:59 之后开（还有 5 天）　下一池官方还没公告"
        return [bn], {}
    buf = io.StringIO()
    with mock.patch.object(_bn, "collect", fake_collect), contextlib.redirect_stdout(buf): rc_bn = cli.cmd_banners(cfg_c)
    out_bn = buf.getvalue()
    p = argparse.ArgumentParser(); p.add_argument("command", choices=["local", "check", "test", "report", "collect-retry", "evidence", "banners"])

    class Chan:
        def __init__(self, ok): self.enabled, self.ok, self.got = True, ok, []
        def send_text(self, *a):
            if not self.ok: raise RuntimeError("refused")
            self.got.append(a)
    bot, sc, copied, real_init = Chan(True), Chan(False), [], notify.Notifier.__init__
    def fake_init(self, cfg): real_init(self, cfg); self.wecom_bot, self.serverchan = bot, sc; self.wecom = Chan(True); self.wecom.enabled = False
    buf2 = io.StringIO()
    with _patched((notify.Notifier, "__init__", fake_init), (notify.Notifier, "_copy_alarm", lambda s, t, b: copied.append(t))), contextlib.redirect_stdout(buf2):
        rc_t = cli.cmd_test(Config())
    txt_t = buf2.getvalue()

    T0, T1 = datetime(2026, 8, 21, 21, 30, tzinfo=SERVER_TZ), datetime(2026, 8, 21, 22, 15, tzinfo=SERVER_TZ)
    def rrec(**kw): return RunRecord(**{"run_id": "2026-08-21/arknights/21-30-00", "script": "MAA", "user": "arknights", "started": T0, "finished": T1, "ok": False, "failed_tasks": ["协议空间"], "raw": {"sanity": 6}, **kw})
    back = collector.payload_to_record(collector.record_to_payload(rrec()))
    entries = [json.loads(x) for x in (fx_dir(Path(__file__), "fixtures") / "ledger-2026-09-14" / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    queue, tests = core_ledger.split_test(entries, [{"since": "2026-09-14T12:50:00+08:00", "until": "2026-09-14T13:50:00+08:00", "what": "MaaEnd"}])
    title, body = core_ledger.format_daily("2026-09-14", queue); b_all = core_ledger.format_daily("2026-09-14", entries)[1]
    check("channel_down/CLI/cmd_test/roundtrip/test_windows",
          ((c_cnt, c_last, "channels_down" in StateStore(os.environ["ARK_STATE_DIR"], read_only=True).section("queues"), l1, l2),
           (rc_ev, "--hours" in no_run, (cfg_c.state_dir / "evidence" / "index.jsonl").exists(), (rcalls, rc_cr),
            (rc_bn, all(w in out_bn for w in ("身赴三途 · 景燃", "库街区｜身赴三途 景燃", "扣下的行", "09-18 03:59 之后开", "--- source problems", "BiliFeedProblem"))),
            set(p._actions[1].choices) >= {"collect-retry", "evidence", "banners"}),
           (len(bot.got), "Server酱: refused" in txt_t, "✅ 已通过 企业微信机器人 发出" in txt_t, "企业微信机器人、Server酱" in txt_t, rc_t, copied),
           (collector.payload_to_record(collector.record_to_payload(rrec(duration_known=False))).duration_known, back.duration_known,
            collector.payload_to_record({"run_id": "z", "script": "MAA", "started": T0.isoformat(), "finished": T1.isoformat(), "ok": False}).duration_known,
            all(getattr(back, f) == getattr(rrec(), f) for f in ("run_id", "script", "user", "started", "finished", "ok", "failed_tasks", "raw")), back.duration_min, back.sanity),
           (len(entries), len(queue), [m["run_id"].rsplit("/", 1)[-1] for m in tests], any(e["run_id"].endswith("MaaEnd-07-20-27") for e in queue),
            [len(core_ledger.split_test(entries, w)[0]) for w in ([], [{"since": "bad"}])],
            len(core_ledger.split_test(entries, [{"since": "2026-09-14T12:50:00+08:00", "until": None}])[1]),
            "13:44→13:47" in body, "终末地" in body, "13:44→13:47" in b_all, "12:58→13:03" in b_all,
            next(e for e in entries if e["run_id"].endswith("06-51-56"))["transitional"], any(w in body for w in ("模拟器启动失败", "10:51　时长未知")), "失败" in title)),
          ((3, "🔌 推送通道故障：企业微信", False, [("企业微信机器人推送失败: boom", False)], [("Server酱推送失败: boom", True)]),
           (1, True, True, (["2026-09-11"], 0), (1, True), True), (1, True, True, False, 1, []), (False, True, True, True, 45, 6),
           (16, 10, ["MaaEnd-08-57-04", "MaaEnd-09-03-54", "MaaEnd-09-06-20", "MaaEnd-09-08-10", "MaaEnd-09-37-59", "MaaEnd-09-43-32"],
            True, [16, 16], 6, False, True, True, False, False, False, False)))


def _part_concurrency():
    """monthcard.json RMW/retries/concurrency, CmdQueue lock safety, StatePusher/Mailbox/channel serialization."""
    _stub_win32(*_SVC, *_COM); import boot_stages
    from ark_relay.core import statestore, texts
    from ark_relay.features import phone

    D, GAMES, sd = date(2026, 9, 26), ["明日方舟", "终末地", "鸣潮"], tmpdir()
    init_ok = [phone.apply(sd, {"game": g, "left": l}, today=D)[0] for g, l in zip(GAMES, (3, 4, 2), strict=True)]
    before_bytes, real_rb, att = (sd / phone.FILE).read_bytes(), Path.read_bytes, {"n": 0}
    def flaky_rb(self):
        if self.name == phone.FILE and att["n"] < 2: att["n"] += 1; raise PermissionError(13, "locked")
        return real_rb(self)
    with _patched((statestore, "LOCK_WAITS", (0.001, 0.001, 0.001)), (Path, "read_bytes", flaky_rb)):
        ok_f, _ = phone.apply(sd, {"game": "鸣潮", "left": 5}, today=D)
    st_f, saved_bytes = phone.status(sd, today=D), (sd / phone.FILE).read_bytes()
    with _patched((statestore, "LOCK_WAITS", (0.001,)),
                  (Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError(13, "locked")) if self.name == phone.FILE else real_rb(self))):
        ok_a, msg_a = phone.apply(sd, {"game": "鸣潮", "left": 10}, today=D); phone.mark_sent(sd, today=D)
        ro = (phone.status(sd, today=D), phone.due_notice(sd, today=D))
    bad_dir = tmpdir(); (bad_dir / phone.FILE).write_bytes(before_bytes[:5])

    cd = tmpdir()
    for g, l in zip(GAMES, (2, 3, 4), strict=True): phone.apply(cd, {"game": g, "left": l}, today=D)
    errs: list = []; bar = threading.Barrier(4)
    def worker(fn):
        try:
            bar.wait(5)
            for i in range(15): fn(i)
        except Exception as exc: errs.append(exc)  # noqa: BLE001
    jobs = [lambda i, g=g, b=b: phone.apply(cd, {"game": g, "left": b + (i % 3)}, today=D) for g, b in zip(GAMES, (2, 3, 4), strict=True)] + [lambda i: (phone.due_notice(cd, today=D), phone.mark_sent(cd, today=D))]
    ths = [threading.Thread(target=worker, args=(j,)) for j in jobs]
    for t in ths: t.start()
    for t in ths: t.join(10)
    raw_c = json.loads((cd / phone.FILE).read_text(encoding="utf-8"))

    q = phone.CmdQueue(tmpdir()); q.add(_order("set_config", "keep-1", value="1-7")); qb = q.path.read_bytes(); real_rt = Path.read_text
    with _patched((statestore, "LOCK_WAITS", (0.001,)),
                  (Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError(13, "locked")) if self.name == phone.CMD_QUEUE_FILE else real_rt(self, *a, **k))):
        rq_err = _raises(lambda: q.add(_order("set_config", "new-2", value="TO-5")))

    active, seen_w, ev1, rel1 = {"n": 0, "max": 0}, [], threading.Event(), threading.Event()
    def slow_pub(why):
        active["n"] += 1; active["max"] = max(active["max"], active["n"])
        try:
            seen_w.append(why)
            if why == "first": ev1.set(); rel1.wait(5)
            else: time.sleep(0.02)
            return True
        finally: active["n"] -= 1
    pusher = phone.StatePusher(slow_pub)
    t1, t2 = threading.Thread(target=pusher, args=("first",)), threading.Thread(target=pusher, args=("second",))
    t1.start(); ev1.wait(5); t2.start(); time.sleep(0.05); ans_mid, max_mid = pusher.answered(time.time()), active["max"]
    rel1.set(); t1.join(5); t2.join(5)

    sd2 = tmpdir(); mb = phone.Mailbox("topic-lock", PIN, sd2); mb.RETRY_AFTER = 0; pe, pr, pc = threading.Event(), threading.Event(), {"n": 0}
    def fake_post(data, kind):
        pc["n"] += 1
        if pc["n"] == 1: mb.last_error = "第一路超时（试了 2 次）"; pe.set(); pr.wait(5); return False
        mb.last_error = ""; return True
    mb._post = fake_post; cfg = types.SimpleNamespace(state_dir=sd2, automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()), okww_dir=str(tmpdir())); ra, rb = [], []
    sv_pl = phone.state_payload; phone.state_payload = lambda c, d: {"at": 1}
    try:
        ta, tb = threading.Thread(target=lambda: ra.append(phone.send_state(mb, cfg, "第一路"))), threading.Thread(target=lambda: rb.append(phone.send_state(mb, cfg, "第二路")))
        ta.start(); pe.wait(5); tb.start(); time.sleep(0.05); pr.set(); ta.join(5); tb.join(5)
    finally: phone.state_payload = sv_pl

    boxes: list = []
    class SlowBox:
        def __init__(self, topic, pin, sd, cos=None, cmd_cos=None):
            boxes.append(self); self.topic, self.cos, self.enabled, self.quota, self.last_error, self.last_route, self._n = topic, cos, True, phone.Quota(sd), "", "", 0
            self._publish_lock = threading.RLock()
        def publish(self, body):
            self._n += 1; time.sleep(0.02)
            if self._n == 2: self.last_route, self.last_error = "", "ntfy 回 502（试了 2 次）"; return False
            self.last_error, self.last_route = "", "腾讯云"; return True
        def report(self): return {"connected": True, "down_since": None, "drops": [], "backlog_missed": False, "backlog_why": "", "backlog_late": None}
        def fetch(self): return []
        def dispatch_backlog(self, cmds, on_cmd, **kw): return 0
        def listen(self, on_cmd, stop, on_backlog): return None
    class QuietHb(FakeHb):
        def cos_report(self): return {"cos": False}
    lg = logging.getLogger("ark.test_phone.conc"); lg.propagate = False; lg.addHandler(logging.NullHandler())
    sv_c = (phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas)
    phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas = SlowBox, QuietHb, (lambda c, d: {"at": 1}), (lambda *a, **k: True)
    try:
        cfg2 = types.SimpleNamespace(phone_topic="t-conc", phone_pin=PIN, state_dir=tmpdir(), cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="")
        push = phone._start_phone_channel(types.SimpleNamespace(stop_event=None), cfg2, types.SimpleNamespace(scripts_running=lambda: False), types.SimpleNamespace(send=lambda *a, **k: []), lg)
        ws = [threading.Thread(target=push, args=(f"并发{i}",)) for i in range(3)]
        for t in ws: t.start()
        for t in ws: t.join(5)
        push("关机前")
    finally: phone.Mailbox, phone.Heartbeat, phone.state_payload, boot_stages.ensure_automas = sv_c
    check("并发/锁安全/串行上报全通过",
          (init_ok, (ok_f, att["n"], sorted(st_f), st_f["鸣潮"]["还剩"]),
           (ok_a, texts.plain(msg_a), ro, (sd / (phone.FILE + ".bad")).exists(), (sd / phone.FILE).read_bytes() == saved_bytes, sorted(phone.status(sd, today=D))),
           (phone.status(bad_dir, today=D), (bad_dir / (phone.FILE + ".bad")).read_bytes()),
           (errs, sorted(g for g in raw_c if g in phone.DAYS), raw_c.get("_notified")), (rq_err, q.path.read_bytes() == qb),
           (ans_mid, max_mid, active["max"], seen_w), ((ra[0][0], ra[0][2]), rb[0][0]), sum(b._n for b in boxes)),
          ([True] * 3, (True, 2, sorted(GAMES), 5), (False, [], ({}, None), False, True, sorted(GAMES)), ({}, before_bytes[:5]),
           ([], sorted(GAMES), D.isoformat()), (True, True), (False, 1, 1, ["first", "second"]), ((False, "第一路超时（试了 2 次）"), True), 5))


def _part_skland_reuse_and_live_progress():
    """森空岛重启/续签复用持久化 cred 防 401、极速在跑脚本进度计算、COS 心跳携带 run、refresh 清缓存即写心跳。"""
    from ark_relay.core import skland
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import phone, resources, snapshot
    from datetime import datetime, timedelta

    sd = tmpdir()
    cfg = types.SimpleNamespace(skland_token="sk-persist-tok", state_dir=sd)
    calls = {"login": 0, "refresh": 0}
    _REAL = (skland.get_did, skland.login, skland.refresh, skland.arknights_uid, skland.endfield_role, skland.endfield_card)
    skland.get_did = lambda: "dId-stable"
    def fake_login(tok, did=""):
        calls["login"] += 1
        return skland.Cred(cred=f"cred-{calls['login']}", token=f"tok-L{calls['login']}", dId=did)
    def fake_refresh(c):
        calls["refresh"] += 1
        return skland.Cred(cred=c.cred, token=f"tok-R{calls['refresh']}", dId=c.dId)
    skland.login, skland.refresh = fake_login, fake_refresh
    skland.arknights_uid = lambda c: "19237299"
    skland.endfield_role = lambda c: ("12345", "1")
    skland.endfield_card = lambda c, r, s: {"detail": {"dungeon": {"curStamina": 120, "maxStamina": 360}}}
    try:
        resources._session["sk"] = None
        first = resources.skland_session(cfg)
        # 模拟中继进程重启：内存清空，但 state.db 已持久化 skland_session
        resources._session["sk"] = None
        second = resources.skland_session(cfg)
        saved_row = StateStore(sd).get("queues", "skland_session")
        # 模拟旧 cred 续签报 401 -> 自动回退重新 login
        resources._session["sk"] = None
        def fail_once_refresh(c):
            calls["refresh"] += 1
            if c.cred == "cred-1":
                raise skland.SklandError("HTTP 401")
            return skland.Cred(cred=c.cred, token="tok-new", dId=c.dId)
        skland.refresh = fail_once_refresh
        third = resources.skland_session(cfg)
    finally:
        (skland.get_did, skland.login, skland.refresh, skland.arknights_uid,
         skland.endfield_role, skland.endfield_card) = _REAL
        resources._session["sk"] = None

    # 极速在跑脚本进度 & COS 心跳携带 run
    sd2 = tmpdir()
    t0 = datetime(2026, 12, 6, 9, 0, 0, tzinfo=SERVER_TZ)
    for idx, dur in enumerate((300, 360, 420), start=1):
        s_dt = t0 - timedelta(days=idx)
        row = {"run_id": f"r{idx}", "script": "MAA", "ok": True,
               "started": s_dt.isoformat(), "finished": (s_dt + timedelta(seconds=dur)).isoformat()}
        (sd2 / f"ledger-{s_dt:%Y-%m-%d}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    snapshot._ACTIVE_RUN.update(script="", started=0)
    snapshot._EST_CACHE.clear()
    snap_maa = {"tasks": [{"task": {
        "info": {"name": "早班", "status": "running"},
        "current": {"log": (
            '[2026-12-06 09:00:10.000][INF][TaskQueueViewModel] <2> Index 0, Type "StartUp", Name 开始唤醒, IsEnable true\n'
            '[2026-12-06 09:00:10.010][INF][TaskQueueViewModel] <2> Index 1, Type "Fight", Name 理智任务, IsEnable true\n'
            '[2026-12-06 09:00:10.011][INF][FightTaskUserControlModel] <2> GetFightStage: from ["DS-2"], selected DS-2\n'
            '[2026-12-06 09:00:10.012][INF][TaskQueueViewModel] <2> Index 2, Type "Infrast", Name 基建换班, IsEnable true\n'
            '[2026-12-06 09:00:15.000][INF][TaskQueueViewModel] <2> 开始任务: 开始唤醒\n'
            '[2026-12-06 09:00:55.000][INF][TaskQueueViewModel] <2> 完成任务: 开始唤醒\n'
            '[2026-12-06 09:00:56.000][INF][TaskQueueViewModel] <2> 开始任务: 理智任务\n'
            '[2026-12-06 09:01:10.000][INF][TaskQueueViewModel] <2> 开始行动 1~10 次, -90理智\n'
        )},
        "scripts": {"order": [{"uid": "u1"}, {"uid": "u2"}, {"uid": "u3"}], "data": {
            "u1": {"info": {"name": "MAA", "status": "运行"}},
            "u2": {"info": {"name": "OK-WW", "status": "等待"}},
            "u3": {"info": {"name": "MaaEnd", "status": "等待"}},
        }},
    }}]}
    p0 = snapshot.live_run_progress(None, sd2, runtime_procs=["MAA", "dnplayer"], automas_snap=snap_maa, now=t0)
    p1 = snapshot.live_run_progress(None, sd2, runtime_procs=["MAA", "dnplayer"], automas_snap=snap_maa, now=t0 + timedelta(seconds=180))
    # 模拟 MAA 实际跑了 720 秒（12 分钟）后切到鸣潮 OK-WW，再跑 300 秒：确认 MAA 永久保真 actual_sec=720 且保持队列真顺序 MAA→OK-WW→MaaEnd
    snap_ww = {"tasks": [{"task": {
        "info": {"name": "早班", "status": "running"},
        "current": {"log": "2026-12-06 09:19:27,390 INFO TaskExecutor ForgeryTask:info_set current_stamina 239\n"},
        "scripts": {"order": [{"uid": "u1"}, {"uid": "u2"}, {"uid": "u3"}], "data": {
            "u1": {"info": {"name": "MAA", "status": "完成"}},
            "u2": {"info": {"name": "OK-WW", "status": "运行"}},
            "u3": {"info": {"name": "MaaEnd", "status": "等待"}},
        }},
    }}]}
    _ = snapshot.live_run_progress(None, sd2, runtime_procs=["ok-ww"], automas_snap=snap_ww, now=t0 + timedelta(seconds=720))
    p_ww = snapshot.live_run_progress(None, sd2, runtime_procs=["ok-ww"], automas_snap=snap_ww, now=t0 + timedelta(seconds=1020))
    step_ef = snapshot._parse_live_step("MaaEnd", "[2026-12-06 09:34:20.133] 任务开始: 🎱基质刷取\n📌目标地点：源石研究园\n[2026-12-06 09:36:44.959] 任务完成: 🎱基质刷取\n[2026-12-06 09:36:45.042] 任务开始: 🔧装备制造\n")
    step_ww = snapshot._parse_live_step("OK-WW", "2026-12-06 09:19:27,390 INFO TaskExecutor ForgeryTask:info_set current_stamina 239\n2026-12-06 09:19:30,210 INFO TaskExecutor ForgeryTask:info_set Teleport to Forgery Challenge 1\n")
    p_idle = snapshot.live_run_progress(None, sd2, runtime_procs=[], automas_snap={"tasks": []}, now=t0 + timedelta(seconds=1400))

    cos_bodies = []
    hb = phone.Heartbeat(TOPIC, sd2, post=lambda p, t: None, cos=types.SimpleNamespace(), live_fn=lambda: p1)
    sv_put = phone._wire.cos_put
    phone._wire.cos_put = lambda cos, key, data, timeout, retry=False: (cos_bodies.append(json.loads(data.decode("utf-8"))), "")[1]
    try:
        hb.cos_beat()
        hb.cos_beat(bye=True)
        snapshot._okww_alive["at"] = 999.0
        beat_calls = []
        fake_hb = types.SimpleNamespace(cos_beat=lambda: beat_calls.append(1), watch=lambda: None)
        fake_push = types.SimpleNamespace(answered=lambda t: True)
        cmd_fn = phone._make_phone_cmd(types.SimpleNamespace(scripts_running=lambda: False), _Notifier(),
                                       logging.getLogger("ark.test_live"), fake_hb, fake_push, sd2)
        cmd_fn({"action": "refresh", "_meta": {"ntfy_time": int(time.time())}})
        cleared_okww = snapshot._okww_alive["at"] is None
    finally:
        phone._wire.cos_put = sv_put
        snapshot._ACTIVE_RUN.update(script="", started=0, queue="")
        snapshot._SHIFT_ACTUAL.clear()

    seg_summary = [(s["script"], s["status"], s["actual_sec"], s["elapsed_sec"]) for s in p_ww["segments"]]
    step_summary = [(s["title"], s["status"], s["detail"]) for s in p0["steps"]]
    ef_steps = [(s["title"], s["status"], s["detail"]) for s in step_ef["steps"]]
    check("森空岛持久复用防401与极速进度心跳",
          ((first["cred"], second["cred"], second["token"], calls["login"], third["cred"],
            bool(saved_row and saved_row.get("tok_sha")), "tok_sha" in first),
           (p0["script"], p0["name"], p0["est_sec"], p0["pct"], p1["pct"], p1["left_sec"], p1["eta"] - p1["started"], p_idle),
           (p0.get("queue"), p0.get("q_idx"), p0.get("q_total"), p0.get("q_next"),
            p0.get("step"), p0.get("step_idx"), p0.get("step_total"),
            step_ef.get("step"), step_ef.get("step_idx"), step_ww.get("step")),
           (seg_summary, step_summary, ef_steps),
           (cos_bodies[0].get("run", {}).get("script"), cos_bodies[0].get("run", {}).get("pct"),
            "run" in cos_bodies[1], cos_bodies[1].get("bye"), len(beat_calls), cleared_okww)),
          (("cred-1", "cred-1", "tok-R2", 2, "cred-2", True, False),
           ("MAA", "明日方舟", 360, 0, 50, 180, 360, None),
           ("早班", 1, 3, ["鸣潮", "终末地"], "刷体力 · 活动关 DS-2（1~10 次）", 2, 3,
            "基建 · 装备制造", 2, "刷体力 · 凝素领域（体力 239）"),
           ([("MAA", "done", 720, 720), ("OK-WW", "running", 0, 300), ("MaaEnd", "pending", 0, 0)],
            [("启动登录", "done", ""), ("刷体力", "running", "活动关 DS-2（1~10 次）"), ("基建", "pending", "换班")],
            [("刷体力", "done", "基质（源石研究园）"), ("基建", "running", "装备制造")]),
           ("MAA", 50, False, True, 1, True)))

    # 回归 2026-12-07：周一鸣潮周常日，母本 Additional Tasks to Run After Daily Task 含周常乐园+周本，
    # 即使启动登录滚出日志窗口也须置顶标已完成，待跑清单提前列周常乐园/周本，且周一预计用时不低估成日常 15 分
    am_dir = tmpdir()
    ok_cfg = am_dir / "data" / "okww_u" / "Default" / "ConfigFile"
    ok_cfg.mkdir(parents=True)
    (ok_cfg / "DailyTask.json").write_text(json.dumps({
        "Which to Farm": "Forgery Challenge",
        "Farm Nightmare Nest for Daily Echo": True,
        "Additional Tasks to Run After Daily Task": [
            "Auto Farm all Nightmare Nest", "Check Weekly Garden", "Teleport and Farm 4C Echo",
        ],
    }), encoding="utf-8")
    (ok_cfg / "FarmEchoTask.json").write_text(json.dumps({
        "Teleport to Boss": "Weekly Challenge", "Which Weekly Boss to Teleport": 1,
    }), encoding="utf-8")
    old_am = os.environ.get("ARK_AUTOMAS_DIR")
    os.environ["ARK_AUTOMAS_DIR"] = str(am_dir)
    try:
        snapshot._EST_CACHE.clear()
        mon_dt = datetime(2026, 12, 7, 10, 12, 0, tzinfo=SERVER_TZ)
        mon_log = (
            "2026-12-07 09:21:00,100 INFO TaskExecutor DailyTask:info_set current task init\n"
            "2026-12-07 09:21:15,100 INFO TaskExecutor DailyTask:wait_login ok\n"
            "2026-12-07 09:28:10,100 INFO TaskExecutor ForgeryTask:current_stamina 80\n"
            "2026-12-07 09:33:05,200 INFO TaskExecutor NightmareNestTask:nightmare nest: 落渊南丘\n"
            "2026-12-07 09:34:05,583 INFO TaskExecutor DailyTask:battle pass\n"
            "2026-12-07 09:34:47,326 INFO TaskExecutor GardenTask:info_set current task garden_start_game\n"
        )
        mon_steps = snapshot._parse_live_step("OK-WW", mon_log)
        mon_est = snapshot._estimate_script_sec(None, "OK-WW", mon_dt)
        planned_titles = [t for t, _ in snapshot._okww_planned_steps()]
        # 模拟中继热重启后 _ACTIVE_RUN 清空且 snap 无 startTime：应从日志最早时间 09:21 恢复已跑时长(~51分)，绝不归零重算
        snapshot._ACTIVE_RUN.update(script="", started=0, queue="")
        mon_snap = {"tasks": [{"task": {"info": {"name": "早班", "status": "running"}, "current": {"log": mon_log},
                               "scripts": {"order": [{"uid": "u1"}], "data": {"u1": {"info": {"name": "OK-WW", "status": "运行"}}}}}}]}
        mon_live = snapshot.live_run_progress(runtime_procs=["ok-ww"], automas_snap=mon_snap, now=mon_dt)
        snapshot._ACTIVE_RUN.update(script="", started=0, queue="")
        check("周一鸣潮周本优先顺序、领奖励不抢跑启动登录且热重启不归零计时",
              ([(s["title"], s["status"]) for s in mon_steps["steps"]], mon_est >= 2100,
               planned_titles[:3], (mon_live or {}).get("elapsed", 0) >= 3000),
              ([("启动登录", "done"), ("刷体力", "done"), ("刷聚落", "done"),
                ("领奖励", "done"), ("周常乐园", "running"), ("周本", "pending")], True,
               ["启动登录", "周本", "刷体力"], True))

        # 回归 2026-12-07 晚班：MAA 日志 GetFightStage selected null + 任务跳过时，绝不显示「刷体力 · null」，而是明写跳过原因
        null_log = (
            '[2026-12-07 21:30:58.005][INF][TaskQueueViewModel] <2> Index 0, Type "StartUp", Name 开始唤醒, IsEnable true\n'
            '[2026-12-07 21:30:58.016][INF][TaskQueueViewModel] <2> Index 1, Type "Fight", Name 理智任务, IsEnable true\n'
            '[2026-12-07 21:30:58.017][INF][FightTaskUserControlModel] <2> GetFightStage: from ["DS-2"], selected null\n'
            '[2026-12-07 21:30:58.017][INF][TaskQueueViewModel] <2> 关卡计划内没有当日开放的关卡\n'
            '[2026-12-07 21:30:58.018][INF][TaskQueueViewModel] <2> 理智作战: 理智任务 任务跳过\n'
            '[2026-12-07 21:30:58.019][INF][TaskQueueViewModel] <2> Index 2, Type "Infrast", Name 基建换班, IsEnable true\n'
            '[2026-12-07 21:30:58.061][INF][TaskQueueViewModel] <2> 开始任务: 开始唤醒\n'
            '[2026-12-07 21:31:41.835][INF][TaskQueueViewModel] <2> 完成任务: 开始唤醒\n'
            '[2026-12-07 21:32:17.333][INF][TaskQueueViewModel] <2> 开始任务: 基建换班\n'
            '[2026-12-07 21:32:51.719][INF][TaskQueueViewModel] <2> 当前设施: 发电站 02\n'
        )
        null_steps = snapshot._parse_live_step("MAA", null_log)
        check("MAA selected null 跳过刷体力不显示字面 null",
              ([(s["title"], s["status"], s["detail"]) for s in null_steps["steps"]],
               snapshot._maa_stage_with_type("null")),
              ([("启动登录", "done", ""), ("刷体力", "pending", "已跳过（DS-2 未开放）"),
                ("基建", "running", "换班 · 发电站 02")], ""))

        # 回归 2026-12-10 见一反十：终末地 16 个英文 taskName 动态译成中文与实跑日志 1:1 去重、
        # 基质分解回收不与基质刷取撞车；方舟权威 TaskQueueViewModel 不凭空追加周本·剿灭；
        # 鸣潮 open_daily 不抢先把「领奖励」标成已完成
        ef_cfg = am_dir / "data" / "maaend_u" / "Default" / "ConfigFile"
        ef_cfg.mkdir(parents=True)
        ef_task_names = [
            "GiftOperator", "GearAssembly", "VisitFriends", "DijiangRewards",
            "CreditShoppingN2", "DeliveryJobs", "SellProduct", "EnvironmentMonitoring",
            "AutoStockpile", "AutoSell", "AutoStockStaple", "TrialOfSwordmancy",
            "DecomposeWeaponEssence", "AutoEssence", "AutoCollect", "DailyRewards",
        ]
        (ef_cfg / "mxu-MaaEnd.json").write_text(json.dumps({
            "instances": [{"id": "automas", "tasks": [
                {"enabled": True, "taskName": tn} for tn in ef_task_names
            ] + [{"enabled": True, "taskName": "__MXU_WEBHOOK__"}]}]
        }), encoding="utf-8")
        ef_log_1210 = (
            "[2026-12-10 09:47:52.867] 任务开始: 💝赠送干员礼物\n"
            "[2026-12-10 09:51:03.037] 任务完成: 💝赠送干员礼物\n"
            "[2026-12-10 09:51:03.114] 任务开始: 🔧装备制造\n"
            "[2026-12-10 09:51:20.269] 任务完成: 🔧装备制造\n"
            "[2026-12-10 09:51:20.314] 任务开始: 🤝拜访好友\n"
            "[2026-12-10 09:52:42.423] 任务完成: 🤝拜访好友\n"
            "[2026-12-10 09:52:42.597] 任务开始: 🎁基建任务\n"
            "[2026-12-10 09:53:44.833] 任务完成: 🎁基建任务\n"
            "[2026-12-10 09:53:44.885] 任务开始: 🛍️信用点购物\n"
            "[2026-12-10 09:55:19.750] 任务完成: 🛍️信用点购物\n"
            "[2026-12-10 09:55:19.798] 任务开始: 🚚转交委托\n"
            "[2026-12-10 09:56:20.637] 任务完成: 🚚转交委托\n"
            "[2026-12-10 09:56:20.689] 任务开始: 🛒据点交易\n"
            "[2026-12-10 09:57:56.156] 任务完成: 🛒据点交易\n"
            "[2026-12-10 09:57:56.200] 任务开始: 🌿环境监测\n"
            "[2026-12-10 09:58:03.050] 任务完成: 🌿环境监测\n"
            "[2026-12-10 09:58:03.099] 任务开始: 📦自动囤货\n"
            "[2026-12-10 09:58:23.770] 任务完成: 📦自动囤货\n"
            "[2026-12-10 09:58:23.817] 任务开始: 💰售卖弹性物资\n"
            "[2026-12-10 09:58:54.903] 任务完成: 💰售卖弹性物资\n"
            "[2026-12-10 09:58:54.959] 任务开始: 🏪购买稳定物资\n"
            "[2026-12-10 10:01:24.473] 任务完成: 🏪购买稳定物资\n"
            "[2026-12-10 10:01:24.531] 任务开始: 🗡️选剑演武\n"
            "[2026-12-10 10:05:20.778] 任务完成: 🗡️选剑演武\n"
            "[2026-12-10 10:05:20.898] 任务开始: ♻️基质分解回收\n"
            "[2026-12-10 10:05:34.046] 任务完成: ♻️基质分解回收\n"
            "[2026-12-10 10:05:34.114] 任务开始: 🎱基质刷取\n"
            "📌目标地点：源石研究园\n"
        )
        ef_1210 = snapshot._parse_live_step("MaaEnd", ef_log_1210)
        ef_1210_steps = ef_1210["steps"]
        has_ascii_id = any(re.search(r"[A-Za-z]{4,}", s["title"]) for s in ef_1210_steps)
        thu_okww = snapshot._parse_live_step("OK-WW", (
            "2026-12-10 09:28:40,100 INFO TaskExecutor DailyTask:wait_login ok\n"
            "2026-12-10 09:29:01,100 INFO TaskExecutor DailyTask:open_daily\n"
            "2026-12-10 09:30:50,315 INFO TaskExecutor TacetTask:info_set current_stamina 240\n"
        ))
        old_ann = snapshot._maa_planned_weekly_annihilation
        snapshot._maa_planned_weekly_annihilation = lambda: True
        try:
            thu_maa = snapshot._parse_live_step("MAA", (
                '[2026-12-10 09:15:30.286][INF][TaskQueueViewModel] <2> Index 0, Type "StartUp", Name 开始唤醒, IsEnable true\n'
                '[2026-12-10 09:15:30.307][INF][TaskQueueViewModel] <2> Index 6, Type "Award", Name 领取奖励, IsEnable true\n'
                '[2026-12-10 09:15:31.000][INF][TaskQueueViewModel] <2> 开始任务: 开始唤醒\n'
                '[2026-12-10 09:15:40.000][INF][TaskQueueViewModel] <2> 完成任务: 开始唤醒\n'
                '[2026-12-10 09:15:41.000][INF][TaskQueueViewModel] <2> 开始任务: 领取奖励\n'
                '[2026-12-10 09:15:50.000][INF][TaskQueueViewModel] <2> 完成任务: 领取奖励\n'
            ))
        finally:
            snapshot._maa_planned_weekly_annihilation = old_ann
        check("三游步骤零英文泄漏、零重复与非周常日不伪造待跑",
              (ef_1210["step_idx"], ef_1210["step_total"], len(ef_1210_steps), has_ascii_id,
               [(s["title"], s["status"]) for s in ef_1210_steps[-4:]],
               any(s["title"] == "领奖励" and s["status"] == "pending" for s in thu_okww["steps"]),
               any(s["title"] == "周本" for s in thu_maa["steps"]),
               (thu_maa["step_idx"], thu_maa["step_total"])),
              (14, 16, 16, False,
               [("基质分解回收", "done"), ("刷体力", "running"), ("采集", "pending"), ("领奖励", "pending")],
               True, False, (2, 2)))
    finally:
        if old_am is None:
            os.environ.pop("ARK_AUTOMAS_DIR", None)
        else:
            os.environ["ARK_AUTOMAS_DIR"] = old_am
        snapshot._EST_CACHE.clear()


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_pack_and_payload, _part_mailbox_cos_and_quota, _part_phone_quiet,
        _part_phone_channel_and_queue, _part_heartbeat_suite, _part_commands_gates,
        _part_resources_and_snapshot, _part_inbox_and_cli, _part_concurrency,
        _part_skland_reuse_and_live_progress]))
