"""Phone COS offline cmd/* channel, dual-write, wire audit, and D2 signoff checks."""
from __future__ import annotations

# ruff: noqa: PLC0415
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, require, run_parts, tmpdir

_SHARED = (check, fails, fx_dir, require, tmpdir)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _stub_win32(*names: str) -> None:
    """Stand-ins for the Windows-only modules the relay imports (pywin32, wmi, ...) on the Mac."""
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


class _FakeInboxCos:
    prefix = "relay"
    host = "bucket.cos.ap-shanghai.myqcloud.com"

    def authorization(self, method, key):
        return f"sig {method} {key}"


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
        t_srv = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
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
                logging.getLogger("ark.test_phone_cos"),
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
    t_srv3 = threading.Thread(target=srv3.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t_srv3.start()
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
        t_srv3.join(2.0)


if __name__ == "__main__":
    sys.exit(run_parts([_part_blocker02_cos_cmd_and_dual_write, _part_wire_audit_h1_m1_m2_m3_low, _part_d2_signoff_fixes]))
