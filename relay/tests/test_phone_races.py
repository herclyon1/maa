"""Phone channel concurrency races, order-ledger durability, 409/NaN guards, and plain-Chinese audit."""
from __future__ import annotations

# ruff: noqa: PLC0415
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, run_parts, tmpdir

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _fakes import FakeHb, Grab, _stub_win32, mem_bucket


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

    @mem_bucket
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

    def _urllib(resp_cls):
        """phone.urllib whose urlopen answers every request with a new resp_cls()."""
        return types.SimpleNamespace(
            request=types.SimpleNamespace(Request=urllib.request.Request, urlopen=lambda r, timeout=None: resp_cls()),
            error=urllib.error,
        )

    def _seed_backlog(cos, tag: str) -> None:
        """The boot backlog [X1, X2, A旧] on COS, cmd_ids <ts ms>-<tag><n>."""
        for idx, (ts_i, val_i, path_i) in enumerate([
            (NOW - 900, "X1", "甲"),
            (NOW - 800, "X2", "乙"),
            (NOW - 700, "A旧", "关卡"),
        ]):
            cid_i = f"{ts_i * 1000}-{tag}{idx}"
            cos.o[f"cmd/{ts_i}-{cid_i}.json"] = _env(ts_i, cid_i, _master(val_i, path_i)).encode("utf-8")

    phone.urllib = _urllib(_EmptyResp)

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
    boot1: list[str] = []
    b1.dispatch_backlog(b1.fetch(), lambda x: boot1.append(x["action"]), started=NOW - 5, log=wire.log)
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
    boot2: list[str] = []
    b2.dispatch_backlog(b2.fetch(), lambda x: boot2.append(x["action"]), started=NOW - 5, log=wire.log)
    b2.close()
    check("V7c：开机与在线巡检合并后每条指令严格只执行 1 次且零并发 LIST",
          (sorted(sweep2 + boot2), c2.concurrent_list, list(c2.o)),
          (["run_now", "set_master"], 1, []))

    print("\n[3. Blocker #2：开机积压 [X1, X2, A旧] 逐条执行期间插入实时 B新 → A旧被拦截，最终值必为 B新]")
    c3 = _RaceCos(del_delay=0.18)
    b3 = channel.Mailbox("t-p2", PIN, tmpdir("race-p2-"), cmd_cos=c3)
    order3: list[tuple[str, str]] = []
    _seed_backlog(c3, "0000000")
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
    check("P2：A旧绝不覆盖 B新且 COS 全部删净",
          (stage_vals, "A旧" in stage_vals, list(c3.o)),
          (["B新"], False, []))

    # 3b. 真实 _start_phone_channel 接线端到端复核 P2：真实 Mailbox + 慢 COS DELETE + 并发实时 B新
    import boot_stages as _bs
    c3_e2e = _RaceCos(del_delay=0.15)
    _seed_backlog(c3_e2e, "e2e0000")
    applied_e2e: list[tuple[str, str]] = []
    done_e2e = threading.Event()
    stop_e2e = threading.Event()

    class _SilentHb(FakeHb):
        def loop(self, stop):
            stop_e2e.wait(3.0)

        def cos_report(self):
            return {"cos": False}

    class _StreamE2E(_EmptyResp):
        status = 200

        def __iter__(self):
            yield (json.dumps({"id": "o-e2e", "time": NOW, "event": "open"}) + "\n").encode("utf-8")
            time.sleep(0.08)
            yield (_line("nB-e2e", NOW, _env(NOW, f"{NOW * 1000}-e2e0bnew", _master("B新"))) + "\n").encode("utf-8")
            stop_e2e.wait(3.0)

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
    phone.urllib = _urllib(_StreamE2E)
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
            logging.getLogger("ark.test_phone_races"),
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
        phone.urllib = _urllib(_EmptyResp)
    stage_e2e = [v for p, v in applied_e2e if p == "关卡"]
    check("P2(_start_phone_channel 真实接线)：A旧被拦、最终关卡为 B新、COS 清净",
          (stage_e2e, "A旧" in stage_e2e, list(c3_e2e.o)),
          (["B新"], False, []))

    print("\n[4. Problem 5 & 认领闸门：防乱序账持久化到 state.json，重启后仅 COS 旧指令 A旧仍被拦截]")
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
    b4_reboot.dispatch_backlog(b4_reboot.fetch(), lambda x: fin4.update(v=x["value"]), started=NOW, log=wire.log)
    # 逐条执行前的认领闸门：同 cmd_id 仅首次放行，旧序不放行
    probe_new = {**_master("C最新"), "_meta": {"sent": NOW, "cmd_id": f"{NOW * 1000}-cccccccc"}}
    probe_old = {**_master("D更旧"), "_meta": {"sent": NOW - 50, "cmd_id": f"{(NOW - 50) * 1000}-dddddddd"}}
    check("P3：重启后最终关卡仍为 B新且旧 COS 副本被删净", (fin4.get("v"), list(c4.o)), ("B新", []))
    check("认领闸门：首次放行 True、同 cmd_id 二次 False、严格更旧 False",
          (b4_reboot.dispatch_one(probe_new, lambda _b: None),
           b4_reboot.dispatch_one(probe_new, lambda _b: None),
           b4_reboot.dispatch_one(probe_old, lambda _b: None)),
          (True, False, False))
    b4_reboot.close()

    print("\n[5. Hazard #4 & #7：50 个匿名错 PIN COS 对象 → 最多 1 条纯中文汇总 WARNING 且 texts.plain() == []]")
    wh5 = Grab()
    wire.log.addHandler(wh5)
    recs5 = wh5.lines
    c5 = _RaceCos()
    for i in range(50):
        c5.o[f"cmd/{NOW}-spam{i:03d}.json"] = _env(
            NOW, f"s{i}", {"action": "skip_shutdown"}, pin=f"guess{i}",
        ).encode("utf-8")
    out5, _, err5 = wire.fetch_cos_cmds(c5, PIN, set(), now=NOW)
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

            do_POST = do_PUT = _go

            def log_message(self, fmt, *a):
                pass

        srv8 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H409)
        threading.Thread(target=srv8.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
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
        "待办文件没配腾讯云存储，本次不拉取",
    ]
    bad_plain = [(m, texts.plain(m)) for m in checked_msgs if texts.plain(m)]
    # 同时确认源码里确实包含这些已整改的纯中文告警且不含已废旧串
    src_joined = "\n".join(
        (relay_root / rel).read_text(encoding="utf-8")
        for rel in (
            "ark_relay/features/phone.py",
            "ark_relay/features/phone_parts/channel.py",
            "ark_relay/features/phone_parts/wire.py",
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

    print("\n[10. 12-25 回归：cos_list 满超时必重试 + _fetch_cos 瞬态抖动不误报 WARNING]")
    from ark_relay.core import notify as _netretry
    t_now = [0.0]
    list_timeouts: list[float] = []

    class _TimeoutOnceCos:
        def list_objects(self, prefix, timeout=8):
            list_timeouts.append(timeout)
            if len(list_timeouts) == 1:
                t_now[0] += timeout  # 模拟第 1 次跑满 8s 才 TimeoutError
                raise TimeoutError("The read operation timed out")
            return ["cmd/ok.json"]

    real_mono, real_sleep = _netretry.time.monotonic, _netretry._sleep
    try:
        _netretry.time.monotonic = lambda: t_now[0]
        _netretry._sleep = lambda s: t_now.__setitem__(0, t_now[0] + s)
        keys_ok, err_ok = wire.cos_list(_TimeoutOnceCos(), "cmd/", 8)
    finally:
        _netretry.time.monotonic, _netretry._sleep = real_mono, real_sleep
    check("cos_list 首次满 8s 超时后留有重试预算并在第 2 次成功（单次仍限 8s）",
          (keys_ok, err_ok, len(list_timeouts), max(list_timeouts) <= 8),
          (["cmd/ok.json"], "", 2, True))

    # _fetch_cos 瞬态失败 1-2 次仅记 INFO，连续失败满 COS_CMD_WARN_AFTER(3) 次才升格 1 条 WARNING，恢复后清零
    import tempfile
    with tempfile.TemporaryDirectory() as td10:
        fail_mode = {"err": True}

        class _FlakyCos:
            def list_objects(self, prefix, timeout=8):
                if fail_mode["err"]:
                    raise TimeoutError("The read operation timed out")
                return []

        box10 = phone.Mailbox("t10", PIN, Path(td10), cmd_cos=_FlakyCos())
        warn_logs: list[str] = []

        class _WarnCap(logging.Handler):
            def emit(self, rec):
                if rec.levelno >= logging.WARNING:
                    warn_logs.append(rec.getMessage())

        cap10 = _WarnCap()
        phone_log = logging.getLogger("ark.phone")
        phone_log.addHandler(cap10)
        real_s2 = _netretry._sleep
        try:
            _netretry._sleep = lambda s: None
            box10._fetch_cos()  # 1st fail -> INFO only
            box10._fetch_cos()  # 2nd fail -> INFO only
            w_after_2 = list(warn_logs)
            box10._fetch_cos()  # 3rd fail -> 1 WARNING
            box10._fetch_cos()  # 4th fail -> still only 1 WARNING
            w_after_4 = list(warn_logs)
            fail_mode["err"] = False
            box10._fetch_cos()  # recovery resets counter
            fail_mode["err"] = True
            box10._fetch_cos()  # 1st fail after recovery -> INFO only again
            w_after_rec1 = list(warn_logs)
        finally:
            _netretry._sleep = real_s2
            phone_log.removeHandler(cap10)
    check("_fetch_cos 1-2 次瞬态失败零 WARNING、满 3 次只报 1 条、恢复后重新计数",
          (w_after_2, w_after_4, w_after_rec1),
          ([], ["从腾讯云补收离线指令没成功，稍后再试"], ["从腾讯云补收离线指令没成功，稍后再试"]))

    # 12-25 #299 回归：COS/ntfy 双路互备兜底送达时（_carried_by_cos / _carried_by_ntfy）带 no_hold 不锁留机
    with tempfile.TemporaryDirectory() as td11:
        box11 = phone.Mailbox("t11", PIN, Path(td11))
        box11.last_error = "连不上：_ssl.c:1064: The handshake operation timed out（试了 2 次）"
        recs11: list[logging.LogRecord] = []

        class _RecCap(logging.Handler):
            def emit(self, rec):
                if rec.levelno >= logging.WARNING:
                    recs11.append(rec)

        cap11 = _RecCap()
        phone_log = logging.getLogger("ark.phone")
        phone_log.addHandler(cap11)
        try:
            box11._carried_by_cos("notice")
            box11._carried_by_ntfy("回 503")
        finally:
            phone_log.removeHandler(cap11)
    from ark_relay.features import errwatch as _errwatch
    check("双路兜底 _carried_by_cos / _carried_by_ntfy 保留 WARNING 且标 no_hold 不锁关机",
          (len(recs11), all(bool(getattr(r, _errwatch.NO_HOLD, False)) for r in recs11)),
          (2, True))


if __name__ == "__main__":
    sys.exit(run_parts([_part_wire_audit_final_race_and_hazards]))
