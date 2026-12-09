"""Batch 6 hardening (DISPATCH-B6-20261129-0229): D-47 boot watchdog wording and shift times,
D-48 queue backend timeouts and the backup cap, D-49 official-news poll throttle across restarts and
fetch retries, D-50 trigger taskId binding / app.log rotation / concurrent tasks, and the single
game-PC address source scripts/mac/lib/host_env.{sh,py}.
"""
from __future__ import annotations

# ruff: noqa: PLC0415
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import time
import types
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from _parts import check, require, run_parts, tmpdir

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
MAC = REPO / "scripts" / "mac"
sys.path.insert(0, str(ROOT))

# The nine scripts wired to host_env (dispatch section 二.2).
_HOST_ENV_SH = ("adbdo.sh", "stream-ins.sh", "estop.sh", "evidence.sh", "winps.sh", "winrun.sh", "watch-run.sh")
_HOST_ENV_PY = ("techlog.py", "mas-api.py", "publish-cos.py", "lib/healthcheck.py")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _put_env(values: dict) -> None:
    for k, v in values.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@contextmanager
def _env(**values):
    """Set (None: drop) environment variables for one block, put back afterwards."""
    saved = {k: os.environ.get(k) for k in values}
    _put_env(values)
    try:
        yield
    finally:
        _put_env(saved)


def _run(cmd: list[str], env: dict, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)


_QUEUES_YAML = (
    "order:\n"
    "  - uid: q1\n"
    "    type: QueueConfig\n"
    "data:\n"
    "  q1:\n"
    "    Info:\n"
    "      Name: 早班\n"
    "      TimeEnabled: true\n"
)


def _automas(prefix: str) -> Path:
    """An AUTO-MAS folder whose config/queues.yaml holds the one queue 早班 (q1), its timer on."""
    d = tmpdir(prefix)
    (d / "config").mkdir()
    (d / "config" / "queues.yaml").write_text(_QUEUES_YAML, encoding="utf-8")
    return d


# ── D-47 ───────────────────────────────────────────────────────────

def _part_d47_watchdog():
    """scripts/watchdog.py speaks of Japan time (the user is in Osaka), no 「有人在用」, the boot
    times are the plug's 08:45 power-up and the board's 21:20 wake, and it stays off."""
    wd = _load("gh_watchdog_b6", REPO / "scripts" / "watchdog.py")
    src = (REPO / "scripts" / "watchdog.py").read_text(encoding="utf-8")
    check("watchdog.py 不再出现「东京」", "东京" in src, False)
    check("watchdog.py 不再出现「有人在用」", "有人在用" in src, False)
    srv = datetime(2026, 11, 29, 9, 20, tzinfo=wd.SERVER_TZ)
    check("both_clocks 写日本时间", wd.both_clocks(srv), "11-29 09:20（日本时间 10:20）")
    late = datetime(2026, 11, 29, 23, 30, tzinfo=wd.SERVER_TZ)
    check("跨日时日本时间带日期", wd.both_clocks(late), "11-29 23:30（日本时间 11-30 00:30）")

    cfg = json.loads((REPO / "queue" / "watchdog.json").read_text(encoding="utf-8"))
    check("enabled 仍是 false（不擅自开启）", cfg.get("enabled"), False)
    checks = cfg["checks"]
    by_label = {v["label"]: v for v in checks.values()}
    check("早上开机从 08:45 算", by_label["早上开机"]["since"], "08:45")
    check("早上收工 boot_since 08:45", by_label["早上收工"]["boot_since"], "08:45")
    check("晚上开机从 21:20 算", by_label["晚上开机"]["since"], "21:20")
    check("晚上收工 boot_since 21:20", by_label["晚上收工"]["boot_since"], "21:20")
    from ark_relay.features import modes
    check("晚上开机时刻 = 中继排班的晚上定时开机", by_label["晚上开机"]["since"],
          os.environ.get("ARK_BOOT_TIMES", "08:40,21:20").split(",")[1].strip())
    check("modes 的默认晚班开机仍是 21:20", "21:20" in modes.BOOT_TIMES, True)
    wf = (REPO / ".github" / "workflows" / "watchdog.yml").read_text(encoding="utf-8")
    crons = re.findall(r"cron: '([^']+)'", wf)
    check("watchdog.json 的检查项和 workflow 的 cron 一一对应", sorted(checks), sorted(crons))

    print("\n[08:40 插座断电那一刻掉线的机器：08:45 起算才报得出来]")
    utc = wd.timezone.utc
    now = datetime(2026, 11, 29, 9, 25, tzinfo=wd.SERVER_TZ).astimezone(utc)
    died_at_cut = datetime(2026, 11, 29, 8, 40, 30, tzinfo=wd.SERVER_TZ).astimezone(utc)
    body = wd.run_check("boot", by_label["早上开机"], died_at_cut, now)
    check("断电时掉线、之后没再上线：报警", body is not None, True)
    check("……报警写日本时间", "日本时间" in (body or ""), True)
    up = (now - timedelta(minutes=2))
    check("08:45 之后上线在线：不报", wd.run_check("boot", by_label["早上开机"], up, now), None)
    off_by = datetime(2026, 11, 29, 10, 50, tzinfo=wd.SERVER_TZ).astimezone(utc)
    still = wd.run_check("shutdown", by_label["早上收工"], off_by - timedelta(minutes=1), off_by)
    check("该关没关：文案不再说有人在用", ("有人在用" in (still or ""), "pause_until" in (still or "")), (False, True))


# ── D-48 ───────────────────────────────────────────────────────────

def _part_d48_queue_timeouts():
    """Each backend step has its own timeout, and every user-facing receipt passes texts.plain() == []."""
    import logging
    import urllib.error

    from ark_relay.core import mastercfg, texts
    from ark_relay.features import commands, queues

    class Backend:
        def __init__(self, slow="", exc=None):
            self.slow, self.exc, self.calls = slow, exc, []
            self.mem = {"q1": {"Info": {"Name": "早班", "TimeEnabled": True}}}
            self.gets = 0

        def __call__(self, path, body=None, timeout=20):
            self.calls.append((path, timeout))
            if path == "/api/queue/get":
                self.gets += 1
                if self.slow == "readback" and self.gets == 2:
                    raise self.exc or urllib.error.URLError(TimeoutError("read operation timed out"))
                if self.slow == "read":
                    raise self.exc or TimeoutError("timed out")
                return {"code": 200, "data": json.loads(json.dumps(self.mem))}
            if path == "/api/queue/update":
                if self.slow == "update":
                    raise self.exc or TimeoutError("timed out")
                self.mem[body["queueId"]]["Info"].update(body["data"]["Info"])
                return {"code": 200}
            raise AssertionError(path)

    captured_logs: list[str] = []

    class _CapHandler(logging.Handler):
        def emit(self, record):
            captured_logs.append(record.getMessage())

    queues.log.addHandler(_CapHandler())
    be = Backend()
    commands._mas = be
    ok, msg = queues.apply(_automas("b6-q-"), "早班", enabled=False)
    check("正常：成功且读回确认", (ok, "调度程序已确认" in msg), (True, True))
    check("正常回执过人话门禁", texts.plain(msg), [])
    check("三步各用自己的等待上限", be.calls,
          [("/api/queue/get", queues.QUEUE_READ_TIMEOUT_S),
           ("/api/queue/update", queues.QUEUE_UPDATE_TIMEOUT_S),
           ("/api/queue/get", queues.QUEUE_READBACK_TIMEOUT_S)])

    timeout_variants = (
        ("TimeoutError", TimeoutError("timed out")),
        ("URLError(TimeoutError)", urllib.error.URLError(TimeoutError("read operation timed out"))),
    )
    for step, words in (("read", ("调度程序没应答", "慢响应超时", f"{queues.QUEUE_READ_TIMEOUT_S} 秒")),
                        ("update", ("没确认", "慢响应超时", f"{queues.QUEUE_UPDATE_TIMEOUT_S} 秒", "下一次读回")),
                        ("readback", ("没确认", "读回", "慢响应超时", f"{queues.QUEUE_READBACK_TIMEOUT_S} 秒"))):
        for vname, exc in timeout_variants:
            captured_logs.clear()
            d = _automas("b6-q-")
            commands._mas = Backend(slow=step, exc=exc)
            ok, msg = queues.apply(d, "早班", enabled=False)
            check(f"{step} 慢({vname})：报失败", ok, False)
            check(f"{step} 慢({vname})：回执说清是哪一步、是超时", [w for w in words if w not in msg], [])
            check(f"{step} 慢({vname})：回执过 texts.plain() 人话门禁", texts.plain(msg), [])
            check(f"{step} 慢({vname})：原始异常写进内部日志",
                  any(type(exc).__name__ in ln for ln in captured_logs), True)
            on_disk = mastercfg.read(d / "config" / "queues.yaml")
            check(f"{step} 慢({vname})：文件不动（后端开着时改文件会被盖回去）",
                  on_disk["data"]["q1"]["Info"]["TimeEnabled"], True)

    print("\n[非超时错误（连接被拒 / URLError / OSError / HTTP 500）全部过 texts.plain()]")
    non_timeout_errs = (
        ("URLError(reset)", urllib.error.URLError(OSError("connection reset by peer"))),
        ("OSError", OSError("broken pipe")),
        ("HTTPError 500", urllib.error.HTTPError("http://x", 500, "Internal Server Error", {}, None)),
        ("ConnectionRefused", ConnectionRefusedError(61, "Connection refused")),
    )
    for step in ("read", "update", "readback"):
        for ename, exc in non_timeout_errs:
            commands._mas = Backend(slow=step, exc=exc)
            ok, msg = queues.apply(_automas("b6-q-"), "早班", enabled=False)
            if step == "read" and isinstance(exc, ConnectionRefusedError):
                # 读列表遇连接被拒走既有改文件回退（成功，不是报错回执）
                check(f"{step} {ename} 改文件回退成功", (ok, "备份 " in msg), (True, True))
            else:
                check(f"{step} {ename}：报失败且过 texts.plain()", (ok, texts.plain(msg)), (False, []))

    print("\n[超时判断与 _no_answer 均纯中文]")
    check("TimeoutError 是超时", queues._timed_out(TimeoutError()), True)
    check("URLError(超时) 是超时", queues._timed_out(urllib.error.URLError(TimeoutError("x"))), True)
    check("连接被拒不是超时", queues._timed_out(urllib.error.URLError(ConnectionRefusedError(61, "r"))), False)
    check("HTTP 500 不是超时", queues._timed_out(urllib.error.HTTPError("http://x", 500, "e", {}, None)), False)
    for exc in (TimeoutError("timed out"), urllib.error.URLError(TimeoutError("read timed out")),
                urllib.error.URLError(ConnectionRefusedError(61, "refused")),
                urllib.error.URLError(OSError("reset")), OSError("broken pipe"),
                urllib.error.HTTPError("http://x", 500, "err", {}, None), ValueError("bad")):
        got = "调度程序" + queues._no_answer(exc, 5)
        check(f"_no_answer({type(exc).__name__}) 过人话门禁", texts.plain(got), [])

    print("\n[改今天跑哪些脚本：超时与非超时错误均明说且过 texts.plain()]")
    state = tmpdir("b6-q-state-")
    for label, exc in (("TimeoutError", TimeoutError("timed out")),
                       ("URLError(timeout)", urllib.error.URLError(TimeoutError("timed out"))),
                       ("ConnectionRefused", ConnectionRefusedError(61, "Connection refused")),
                       ("URLError", urllib.error.URLError(OSError("connection reset"))),
                       ("OSError", OSError("broken pipe"))):
        def _fail(path, body=None, timeout=20, exc=exc):
            raise exc
        commands._mas = _fail
        ok, msg = queues.apply(_automas("b6-q-"), "早班", scripts=["MAA"], state_dir=state)
        check(f"脚本清单({label})：报失败、含调度程序没应答且过人话门禁",
              (ok, "调度程序没应答" in msg, texts.plain(msg)), (False, True, []))
        if queues._timed_out(exc):
            check(f"脚本清单({label})：说慢响应超时", "慢响应超时" in msg, True)

    ok, msg = queues.apply(_automas("b6-q-"), "早班", enabled="false")
    check("非布尔开关回执过人话门禁", (ok, texts.plain(msg)), (False, []))


def _part_d48_backup_cap():
    """A queue edit backs queues.yaml up into <state>/backups/queues.yaml/, never next
    to it in AUTO-MAS's config folder, and keeps the newest config.BACKUP_KEEP; a failed write
    leaves the file as it was."""
    from ark_relay.core import config, texts
    from ark_relay.features import commands, queues

    def down(path, body=None, timeout=20):
        raise ConnectionRefusedError("backend down")

    d = _automas("b6-bak-")
    cfg = d / "config"
    qc = cfg / "queues.yaml"
    others = ["QueueConfig.bak-20261101-120000.json", "notes.txt"]     # not ours to touch
    for n in others:
        (cfg / n).write_text("x", encoding="utf-8")
    bdir = d / "state" / "backups" / "queues.yaml"

    os.environ["ARK_STATE_DIR"] = str(d / "state")
    commands._mas = down
    for i in range(config.BACKUP_KEEP + 3):
        ok, msg = queues.apply(d, "早班", enabled=bool(i % 2))
        require(f"后端不在：第 {i + 1} 次改文件成功", ok, msg)
    kept = sorted(p.name for p in bdir.iterdir())
    check("AUTO-MAS 的 config 文件夹里一份备份都没多", sorted(p.name for p in cfg.iterdir()),
          sorted(["queues.yaml", *others]))
    check(f"状态目录里只留 {config.BACKUP_KEEP} 份", len(kept), config.BACKUP_KEEP)
    new = re.search(r"备份 (\S+?)）", msg)
    check("刚留的这份是保留的最新一份", bool(new) and new.group(1) == kept[-1], True)

    print("\n[写失败：原文件没动，说清楚]")
    before = qc.read_bytes()

    def broken(path, text):
        raise OSError("disk full")
    queues.atomic_write_text = broken
    ok, msg = queues.apply(d, "早班", enabled=False)
    check("写失败：报原文件没动且过人话门禁", (ok, "原文件没动" in msg, texts.plain(msg)), (False, True, []))
    check("写失败：文件一个字节没变", qc.read_bytes(), before)


# ── D-49 ───────────────────────────────────────────────────────────

def _part_d49_poll_throttle():
    """The 30-minute official-news throttle survives a restart (state.json), a clock set wrong
    does not block it for good, and a failed fetch is retried after NEWS_RETRY_AFTER_FAIL_S."""
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import ak_activity as ak

    store = StateStore(tmpdir("b6-ak-"))
    w0 = 1_800_000_000.0

    def poll(key="k", wall=w0, *, force=False, st=store, restart=True):
        """ak._should_poll_news for `key` at `wall`; restart=True first forgets the in-process throttle."""
        if restart:
            ak._last_news_poll.clear()
        return ak._should_poll_news(key, get=None, force_news=force, store=st, wall=wall)

    with _env(ARK_AK_ACTIVITY_NO_NET=None):
        check("第一次：拉", poll(), True)
        mark = store.get("marks", ak.NEWS_POLL_MARK)
        check("拉的时刻写进 state.json", (mark or {}).get("at"), w0)
        check("同一进程 10 分钟后：不拉", poll(wall=w0 + 600, restart=False), False)
        check("重启后 10 分钟：仍不拉（读回 state.json）", poll(wall=w0 + 600), False)
        check("……重启后内存节流接上了", "k" in ak._last_news_poll, True)
        check("重启后过了 30 分钟：拉", poll(wall=w0 + 1801), True)
        check("force_news：照拉", poll(wall=w0 + 1802, force=True), True)

        print("\n[记坏了、时钟拨乱了]")
        store.set("marks", ak.NEWS_POLL_MARK, {"at": w0 + 99999})
        check("记的时刻在将来很远：作废，照拉", poll(), True)
        for bad in ("abc", {"at": "x"}, {"no": 1}, None):
            store.set("marks", ak.NEWS_POLL_MARK, bad)
            check(f"记坏了（{bad!r}）：照拉", poll(), True)
        check("没有 store（老调用法）：照旧只按内存节流",
              (poll("k2", None, st=None), poll("k2", None, st=None, restart=False)), (True, False))

        print("\n[拉失败：5 分钟后再试，不等满 30 分钟]")
        ak._last_news_poll.clear()
        ak._note_news_failed("k3", store, wall=w0)
        check("失败后 1 分钟（重启过）：不拉", poll("k3", w0 + 60), False)
        check("失败后过了重试间隔：拉", poll("k3", w0 + ak.NEWS_RETRY_AFTER_FAIL_S + 1), True)

        print("\n[节流那条记录不算活动]")
        check("节流记录不进已提醒的标识", ak.NEWS_POLL_MARK.removeprefix("ak_activity:") in ak._recorded_ids(store),
              False)

        class _Broken:
            def get(self, *a, **k):
                raise OSError("locked")

            def set(self, *a, **k):
                raise OSError("locked")
        check("状态文件读写都坏：不抛错、照拉", poll("k4", st=_Broken()), True)

    with _env(ARK_AK_ACTIVITY_NO_NET="1"):
        check("ARK_AK_ACTIVITY_NO_NET=1：一律不拉", poll("k5", force=True), False)

    print("\n[step：官网拉失败时挪节流时刻；用 get 注入时不写]")
    sd = tmpdir("b6-ak-eng-")
    eng = types.SimpleNamespace(
        cfg=types.SimpleNamespace(state_dir=sd, automas_dir=None, maa_dir=None),
        state=types.SimpleNamespace(store=StateStore(sd), dir=sd),
        notifier=types.SimpleNamespace(send_group=lambda title, body: []),
    )

    def boom(**_kw):
        raise OSError("network down")
    ak.fetch_official_activities = boom
    with _env(ARK_AK_ACTIVITY_NO_NET=None):
        ak._last_news_poll.clear()
        got = ak.step(eng, now=datetime.now(tz=ak.SERVER_TZ), cache_path=sd / "none.json")
        at = (eng.state.store.get("marks", ak.NEWS_POLL_MARK) or {}).get("at", 0)
        check("拉失败：本轮照常走完（0 条）", got, [])
        check("拉失败：节流时刻往前挪到「重试间隔后可再拉」",
              abs((time.time() - at) - (ak.NEWS_CHECK_INTERVAL_S - ak.NEWS_RETRY_AFTER_FAIL_S)) < 30, True)
    sd2 = tmpdir("b6-ak-eng2-")
    eng.state.store = StateStore(sd2)
    ak.step(eng, now=datetime.now(tz=ak.SERVER_TZ), cache_path=sd2 / "none.json",
            get=lambda url: (_ for _ in ()).throw(OSError("x")))
    check("用 get 注入（测试/手动）：不写节流记录", eng.state.store.get("marks", ak.NEWS_POLL_MARK), None)


def _part_d49_fetch_retry_and_edges():
    """_http_text retries network trouble (not 4xx), and odd list pages or items never lose the rest."""
    import http.client
    import urllib.error
    import urllib.request

    from _fakes import _Resp2
    from ark_relay.features import ak_activity as ak

    with mock.patch.object(urllib.request, "urlopen", urllib.request.urlopen):
        for label, errs, want_calls, want_ok in (
            ("两次断网后第三次成功", [urllib.error.URLError(OSError("reset")), TimeoutError("t")], 3, True),
            ("503 一直失败：试满 3 次后抛出", [urllib.error.HTTPError("u", 503, "x", {}, None)] * 3, 3, False),
            ("404：不重试", [urllib.error.HTTPError("u", 404, "x", {}, None)], 1, False),
            ("读到一半断了：重试", [http.client.IncompleteRead(b"")], 2, True),
            ("解析类错误：不重试", [ValueError("bad")], 1, False),
        ):
            calls, slept = [], []
            queue = list(errs)

            def fake(req, timeout=None, queue=queue, calls=calls):
                calls.append(req.full_url)
                if queue:
                    raise queue.pop(0)
                return _Resp2(b"ok")
            urllib.request.urlopen = fake
            try:
                got = ak._http_text("https://example.invalid/x", sleep=slept.append)
                ok = got == "ok"
            except Exception:  # noqa: BLE001 - the outcome is what is checked
                ok = False
            check(f"{label}：调用次数", len(calls), want_calls)
            check(f"{label}：结果", ok, want_ok)
            check(f"{label}：两次之间的等待", slept, list(ak.NEWS_HTTP_BACKOFF_S[:max(0, want_calls - 1)])
                  if (want_ok or want_calls > 1) else [])

    print("\n[displayTime 各种怪值]")
    now = datetime.now(tz=ak.SERVER_TZ)
    sec = 1794906000
    check("秒", ak._posted_at(sec).timestamp(), float(sec))
    check("毫秒按毫秒读", ak._posted_at(sec * 1000).timestamp(), float(sec))
    check("字符串数字", ak._posted_at(str(sec)).timestamp(), float(sec))
    for bad in (None, "abc", -5, 0, float("nan"), 1e300, [1]):
        check(f"怪值 {bad!r} 退回现在", abs((ak._posted_at(bad) - now).total_seconds()) < 60, True)

    print("\n[列表页的边界]")
    bulletin = ("<p>一、SideStory「雪山降临1101」限时复刻开启</p>"
                "<p>活动关卡开启时间：11月22日 04:00 - 12月02日 03:59</p>")
    page1 = {"code": 0, "data": {"end": False, "list": [
        "not a dict", None,
        {"cid": "2808", "displayTime": "abc", "title": "[活动预告]SideStory「雪山降临1101」复刻即将开启"},
    ]}}

    def get(url, page1=page1):
        if "page=1" in url:
            return json.dumps(page1, ensure_ascii=False)
        raise TimeoutError("page 2 slow")
    acts = ak.fetch_official_activities(get=get, post_text=lambda cid: bulletin)
    check("第 2 页拉不到：第 1 页的活动照样拿到", [a.name for a in acts], ["雪山降临1101"])
    for label, body in (("不是 JSON", "<html>"), ("是数组", "[]"), ("code 不是 0", '{"code": 5}')):
        try:
            ak.fetch_official_activities(get=lambda url, body=body: body)
            raised = ""
        except ValueError as exc:
            raised = str(exc)
        check(f"第 1 页{label}：抛 ValueError 并说第几页", "第 1 页" in raised, True)
    check("list 不是列表：当空页",
          ak.fetch_official_activities(get=lambda url: '{"code": 0, "data": {"list": {"a": 1}}}'), [])
    check("data 不是对象：当空页", ak.fetch_official_activities(get=lambda url: '{"code": 0, "data": 3}'), [])


# ── D-50 ───────────────────────────────────────────────────────────

# 12-09 早班（北京 09:00）真机 runtime-snapshot 09:01:12 那一个任务（GET 只读取回，只留 trigger.py 读的字段）
REAL_0909 = {"tasks": [{"taskId": "86b62024-f353-4ab7-b9c3-bbdf47dd00fa", "mode": "AutoProxy", "trigger": "timed", "targetId": "cc32e55a-55d0-408d-980d-642e66d111ae",
                        "task": {"info": {"status": "running"}}}]}


def _part_d50_snapshot():
    """Who started a task comes from AUTO-MAS's runtime-snapshot `trigger` (its app.log stopped
    logging 「创建任务…触发来源」 with the 2026-11-16 update): remembered every tick, read back."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import trigger
    from _fakes import _LogGrab

    def at(hh, mm, ss=0):
        return datetime(2026, 12, 9, hh, mm, ss, tzinfo=SERVER_TZ)

    print("[12-09 早班真机快照回放：定时开的，不算手动]")
    s = tmpdir("b6-snap-")
    trigger.remember(s, REAL_0909, at(9, 0, 5))
    got = trigger.read(s)
    check("读回 trigger=timed、还开着", [(t.id, t.source, t.ended) for t in got], [(REAL_0909["tasks"][0]["taskId"], "timed", None)])
    check("早班那趟不是人手动开的", (trigger.hand_started(s, at(9, 0, 3)), trigger.hand_started_task(got[0], s)), (None, False))
    trigger.remember(s, {"tasks": []}, at(9, 40))
    check("快照里没了＝结束了，结束时刻是最后一次看见", [t.ended for t in trigger.read(s)], [at(9, 0, 5)])
    trigger._SEEN.clear()
    check("写进了文件：重启后读得回", [(t.source, t.ended) for t in trigger.read(s)], [("timed", at(9, 0, 5))])

    print("\n[按 AUTO-MAS 源码 manual 的写法造的快照：人开的，留机、不补跑]")
    MAN = {"tasks": [{"taskId": "66666666-0000-0000-0000-000000000006", "mode": "AutoProxy", "trigger": "manual",
                      "task": {"info": {"status": "running"}}}]}
    s2 = tmpdir("b6-snap-man-")
    trigger.remember(s2, MAN, at(14, 0, 3))
    hand = trigger.hand_started(s2, at(14, 0, 1))
    check("没有中继派发记录：判成人手动开的", hand and hand.id, MAN["tasks"][0]["taskId"])
    s3 = tmpdir("b6-snap-relay-")
    trigger.note_dispatch(s3, "脚本 MAA", now=at(14, 0, 0))
    trigger.note_dispatch(s3, "脚本 MAA", now=at(14, 0, 1), task_id=MAN["tasks"][0]["taskId"])
    rec = json.loads((s3 / trigger.DISPATCH_FILE).read_text(encoding="utf-8"))
    check("中继派发：先记、调度程序回的 taskId 补到同一条上", [(r["what"], r.get("task_id")) for r in rec],
          [("脚本 MAA", MAN["tasks"][0]["taskId"])])
    trigger.remember(s3, MAN, at(14, 3, 0))      # 晚了 3 分钟才看见也只按 taskId 认
    check("中继自己派的 manual：不算人开的", trigger.hand_started(s3, at(14, 0, 1)), None)

    print("\n[快照里读不到 trigger：当场报群（WARNING），同一种只报一次]")
    g = _LogGrab()
    trigger.log.addHandler(g)
    trigger._UNKNOWN_SAID.clear()
    try:
        for n in range(2):
            trigger.remember(tmpdir("b6-snap-bad-"), {"tasks": [{"taskId": f"7777777{n}-x", "mode": "AutoProxy"}]}, at(15, 0))
    finally:
        trigger.log.removeHandler(g)
    check("报了一次 WARNING", [r.levelname for r in g.records if "触发原因" in r.getMessage()], ["WARNING"])
    check("快照问不到（None）：什么都不记", (trigger.remember(s, None), [t.id for t in trigger.read(tmpdir())]), (None, []))


# 12-08 早班真机 AUTO-MAS app.log（11-16 更新后的写法：MAA 的日志名就叫「MAA」、尝试行写「账号 …」、
# 脚本开跑是「<脚本> 调度器 | <uid>已锁定」）。只读取回，原样照抄。
REAL_APPLOG_1208 = """\
2026-12-08 09:00:07.385 | SUCCESS  | MAA 调度器 | 754d129e-d587-435b-b75f-a0b91aac7020已锁定, MAA配置提取完成
2026-12-08 09:00:33.757 | INFO     | MAA | 账号 arknights - 模式: Routine - 尝试次数: 1/3
2026-12-08 09:00:36.604 | INFO     | MAA | MAA 进程已创建: D:\\ark\\maa\\MAA.exe - PID: 16512
2026-12-08 09:19:06.395 | INFO     | MAA | MAA 任务结果: Success!, 日志锁已释放
2026-12-08 09:19:07.545 | SUCCESS  | OK-WW 调度器 | c5e96ddc-aae9-4a73-b6fe-1312a417382d 已锁定，OK-WW 账号配置已提取
2026-12-08 09:19:07.867 | INFO     | OK-WW 自动代理 | 账号 wuwa - 尝试次数: 1/3
2026-12-08 09:41:35.359 | INFO     | OK-WW 自动代理 | OK-WW 任务结果: Success!, 日志锁已释放
2026-12-08 09:42:22.604 | SUCCESS  | MaaEnd 调度器 | 59da8762-8fa7-4260-8aee-10f9ca00097a已锁定, MAAEnd配置提取完成
2026-12-08 09:42:22.689 | INFO     | MaaEnd 自动代理 | 账号 endfield - 原配置阶段尝试次数: 1/1
2026-12-08 10:04:37.941 | INFO     | MaaEnd 自动代理 | MaaEnd 任务结果: Success!, 日志锁已释放
"""


def _part_applog_1116_shapes():
    """runwatch / collector read AUTO-MAS's app.log as it is written since its 11-16 update."""
    from ark_relay.core import collector
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import runwatch

    at = lambda hms: datetime.fromisoformat(f"2026-12-08T{hms}").replace(tzinfo=SERVER_TZ)
    lines = REAL_APPLOG_1208.splitlines()
    al = runwatch.AppLog(None); outs = al.feed(lines)
    check("12-08 真日志：三个脚本的尝试行、MAA 的动静、最后开跑的脚本都读得到", (
        outs, {k: v[:2] + (v[2].strftime("%H:%M:%S"),) for k, v in al._attempt.items()},
        al.activity_at.get("MAA"), al._started_uid,
        [(m.group(2), m.group(1)) for line in lines if (m := collector._RESULT_LINE.match(line))]),
        ([], {"MAA": (1, 3, "09:00:33"), "OK-WW": (1, 3, "09:19:07"), "MaaEnd": (1, 1, "09:42:22")},
         at("09:19:06"), "59da8762-8fa7-4260-8aee-10f9ca00097a",
         [("MAA", "2026-12-08 09:19:06"), ("OK-WW", "2026-12-08 09:41:35"), ("MaaEnd", "2026-12-08 10:04:37")]))
    # 超时与配置检查没过：照 AUTO-MAS 源码的写法（maa_adapter auto_proxy.py「MAA 进程超时」、MaaEnd manager.py）
    al2 = runwatch.AppLog(None)
    t = al2.feed(lines[:3] + ["2026-12-08 09:40:00.100 | INFO     | MAA | MAA 任务结果: MAA 进程超时, 日志锁已释放"])
    al2.feed(lines[7:8] + ["2026-12-08 09:42:23.000 | WARNING  | MaaEnd 调度器 | 未通过配置检查: 未设置用户"])
    check("MAA 超时进超时告警、MaaEnd 配置检查没过记在它自己名下",
          ([(x.script, x.what, x.attempt, x.of, x.began) for x in t], [(k.script, k.uid) for k in al2.take_skips()]),
          ([("MAA", "进程超时", 1, 3, at("09:00:33"))], [("MaaEnd", "59da8762-8fa7-4260-8aee-10f9ca00097a")]))


def _part_d50_binding():
    """A dispatch record with a taskId matches that task only; without one, given the task list,
    one record claims one task (the one created right after it); a known taskId is judged alone."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import trigger

    def at(hh, mm, ss=0):
        return datetime(2026, 11, 29, hh, mm, ss, tzinfo=SERVER_TZ)

    def task(tid, created, source=trigger.MANUAL):
        return trigger.Task(tid, "AutoProxy", source, created)

    relay_t = task("11111111-0000-0000-0000-000000000001", at(10, 0, 2))
    person = task("22222222-0000-0000-0000-000000000002", at(10, 0, 20))
    tasks = [relay_t, person]

    print("[不带 taskId 的老记录]")
    s = tmpdir("b6-bind-")
    trigger.note_dispatch(s, "队列 早班", now=at(10, 0, 0))
    rec = json.loads((s / trigger.DISPATCH_FILE).read_text(encoding="utf-8"))
    check("不带 taskId：记录里没有 task_id", "task_id" in rec[0], False)
    check("没给任务列表：两个都算中继的（原来的判法）",
          (trigger.hand_started_task(relay_t, s), trigger.hand_started_task(person, s)), (False, False))
    check("给了任务列表：紧跟记录建的那个是中继的",
          trigger.hand_started_task(relay_t, s, tasks), False)
    check("……同一分钟里人点的那个算人开的", trigger.hand_started_task(person, s, tasks), True)
    early = task("33333333-0000-0000-0000-000000000003", at(9, 59, 57))
    check("记录前 3 秒就有的人点任务：不抢中继那个",
          (trigger.hand_started_task(relay_t, s, [early, relay_t]),
           trigger.hand_started_task(early, s, [early, relay_t])), (False, True))
    check("窗口里只有记录前的那个：仍按原窗口认给中继",
          trigger.hand_started_task(early, s, [early]), False)

    print("\n[带 taskId 的记录：只认那一个]")
    s2 = tmpdir("b6-bind2-")
    trigger.note_dispatch(s2, "脚本 MAA", now=at(10, 0, 0), task_id=" 11111111-0000-0000-0000-000000000001 ")
    rec2 = json.loads((s2 / trigger.DISPATCH_FILE).read_text(encoding="utf-8"))
    check("记录里存了去掉空白的 task_id", rec2[0].get("task_id"), "11111111-0000-0000-0000-000000000001")
    check("没给列表：写明的那个是中继的", trigger.hand_started_task(relay_t, s2), False)
    check("没给列表：窗口里别的手动任务不再被套成中继的", trigger.hand_started_task(person, s2), True)
    check("短 id（≥8 位前缀）也认",
          trigger.hand_started_task(task("11111111", at(10, 0, 2)), s2), False)
    check("不到 8 位的前缀不认", trigger._same_task("1111", "11111111-0000"), False)
    check("给了列表：结果一样", (trigger.hand_started_task(relay_t, s2, tasks),
                                trigger.hand_started_task(person, s2, tasks)), (False, True))

    print("\n[多任务并发：知道 taskId 就只按它判]")
    sched = task("44444444-0000-0000-0000-000000000004", at(9, 0), source="timed")
    hand = task("55555555-0000-0000-0000-000000000005", at(9, 10))
    both = [sched, hand]
    s3 = tmpdir("b6-bind3-")
    check("不给 task_id：同时开着定时任务 → None（原来的保守判法）",
          trigger.hand_started_at(both, at(9, 20), s3), None)
    check("给了人开那个的 task_id：判成人开的",
          (trigger.hand_started_at(both, at(9, 20), s3, task_id=hand.id) or task("-", at(0, 0))).id, hand.id)
    check("给了定时那个的 task_id：None", trigger.hand_started_at(both, at(9, 20), s3, task_id=sched.id), None)
    check("给的 task_id 日志里没有：退回保守判法",
          trigger.hand_started_at(both, at(9, 20), s3, task_id="99999999-zzzz"), None)
    check("只有人开那个开着：照旧判成人开的", trigger.hand_started_at(both[1:], at(9, 20), s3).id, hand.id)

    print("\n[hand_started 从记下的快照读，task_id 一路传下去]")
    trigger.remember(s3, {"tasks": [{"taskId": sched.id, "mode": "AutoProxy", "trigger": "timed"},
                                    {"taskId": hand.id, "mode": "AutoProxy", "trigger": "manual"}]}, at(9, 15))
    check("hand_started 不给 task_id：None", trigger.hand_started(s3, at(9, 20)), None)
    check("hand_started 给 task_id：人开的那个", (trigger.hand_started(s3, at(9, 20), task_id=hand.id[:8])
                                               or task("-", at(0, 0))).id, hand.id)

    print("\n[记录文件里混进坏条目：不崩、照样记新的]")
    s4 = tmpdir("b6-bind4-")
    (s4 / trigger.DISPATCH_FILE).write_text(json.dumps(["junk", 3, {"at": "bad"},
                                                        {"at": at(10, 0).isoformat(), "what": "x"}]),
                                            encoding="utf-8")
    check("坏条目不影响判定", trigger.hand_started_task(relay_t, s4, tasks), False)
    trigger.note_dispatch(s4, "y", now=at(10, 5))
    kept = json.loads((s4 / trigger.DISPATCH_FILE).read_text(encoding="utf-8"))
    check("非对象和坏时间的坏条目被清掉，新记录追加", [k.get("what") for k in kept], ["x", "y"])


# ── host_env ───────────────────────────────────────────────────────

# ARK_MAS_PORT edge case -> the port both host_env.py and host_env.sh must give
_PORT_CASES = {None: 36163, "": 36163, "  ": 36163, "\t\n\r ": 36163, "39999": 39999, " 39999 ": 39999,
               "36164\n": 36164, "\t 36164 \r\n": 36164, "abc": 36163, "0": 36163, "65535": 65535, "65536": 36163,
               "123456": 36163, "+80": 36163, "1_0": 36163, "０８": 36163, "08080": 8080, " 08080\n": 8080,
               "-1": 36163, "36164\n99": 36163, "\u300036164\u3000": 36163, "36163;rm": 36163, "$(id)": 36163}
_HOST_CASES = (None, "", "   ", "\t\n\r ", "127.0.0.9", " 127.0.0.9 ", "\t127.0.0.9\n")


def _sh_values(host, port) -> tuple[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("ARK_HOST", "ARK_MAS_PORT")}
    if host is not None:
        env["ARK_HOST"] = host
    if port is not None:
        env["ARK_MAS_PORT"] = port
    lib = MAC / "lib" / "host_env.sh"
    r = _run(["bash", "-c", f'set -euo pipefail; . "{lib}"; printf "%s|%s" "$ARK_GAME_HOST" "$ARK_GAME_MAS_PORT"'],
             env, timeout=10)
    out = r.stdout.split("|")
    return (out[0], out[1]) if r.returncode == 0 and len(out) == 2 else (f"rc={r.returncode}", r.stderr)


def _part_host_env_values():
    """host_env.py and host_env.sh give the exact same address and port for every edge case, including whitespace."""
    he = _load("host_env_b6", MAC / "lib" / "host_env.py")
    sh = (MAC / "lib" / "host_env.sh").read_text(encoding="utf-8")
    check("两边默认地址一模一样", re.search(r'^ARK_HOST_DEFAULT="([^"]+)"', sh, re.M).group(1), he.DEFAULT_GAME_HOST)
    check("两边默认端口一模一样", int(re.search(r'^ARK_MAS_PORT_DEFAULT="([^"]+)"', sh, re.M).group(1)),
          he.DEFAULT_MAS_PORT)
    for port, want_port in _PORT_CASES.items():
        with _env(ARK_MAS_PORT=port):
            check(f"py 端口 {port!r}", he.mas_port(), want_port)
    for host in _HOST_CASES:
        want_host = "127.0.0.9" if host and host.strip() == "127.0.0.9" else he.DEFAULT_GAME_HOST
        with _env(ARK_HOST=host):
            check(f"py 地址 {host!r}", he.game_host(), want_host)
    with _env(ARK_HOST="10.0.0.5", ARK_MAS_PORT="4000"):
        check("mas_base 默认用游戏机地址", he.mas_base(), "http://10.0.0.5:4000")
        check("mas_base 给本机地址", he.mas_base("127.0.0.1"), "http://127.0.0.1:4000")

    print("\n[bash 与 Python 100% 逐个对拍（含首尾空格/换行/纯空白，零分歧）]")
    for port in _PORT_CASES:
        with _env(ARK_MAS_PORT=port, ARK_HOST=None):
            py_port = he.mas_port()
        check(f"sh 端口 {port!r} 与 py 100% 一致", _sh_values(None, port), (he.DEFAULT_GAME_HOST, str(py_port)))
    for host in _HOST_CASES:
        with _env(ARK_HOST=host, ARK_MAS_PORT=None):
            py_host = he.game_host()
        check(f"sh 地址 {host!r} 与 py 100% 一致", _sh_values(host, None), (py_host, str(he.DEFAULT_MAS_PORT)))
    check("sh 载入后不改调用方的 ARK_HOST/ARK_MAS_PORT", "export" in re.sub(r"#.*", "", sh), False)


def _code_literals(text: str, needle: str) -> list[str]:
    """Code constants (not docstrings) holding `needle`, as "line:value"."""
    import ast
    tree = ast.parse(text)
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skip.add(id(first.value))
    return [f"{n.lineno}:{n.value!r}" for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and id(n) not in skip and needle in str(n.value)]


def _part_host_env_wiring():
    """The game machine's address is written only in lib/host_env.sh / host_env.py. Every script takes it
    from there; a copy without lib/ stops with a loud error instead of falling back to an address of its own."""
    he = _load("host_env_b6w", MAC / "lib" / "host_env.py")
    ip = re.escape(he.DEFAULT_GAME_HOST)
    print("[整仓只有 host_env.sh / host_env.py 写着游戏机地址]")
    owners = {MAC / "lib" / "host_env.sh", MAC / "lib" / "host_env.py"}
    where = []
    for top in (REPO / "scripts", REPO / "packaging", REPO / "relay" / "ark_relay"):
        for f in sorted(top.rglob("*")):
            if f.is_file() and f.suffix in (".sh", ".py", ".ps1", ".cmd", ".bat", ".json", ".mjs") and f not in owners \
                    and "__pycache__" not in f.parts and re.search(ip, f.read_text(encoding="utf-8", errors="replace")):
                where.append(str(f.relative_to(REPO)))
    for f in sorted(REPO.glob("relay/*.py")):
        if re.search(ip, f.read_text(encoding="utf-8", errors="replace")):
            where.append(str(f.relative_to(REPO)))
    check("scripts/ packaging/ relay 代码里再没有第二处写着游戏机地址（注释也算）", where, [])
    for name in (*_HOST_ENV_SH, "deploy-relay.sh"):
        text = (MAC / name).read_text(encoding="utf-8")
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        check(f"{name} 载入 lib/host_env.sh 并用 $ARK_GAME_HOST",
              "host_env.sh" in code and '"$ARK_GAME_HOST"' in code, True)
        check(f"{name} 找不到 host_env.sh 就报错退出（不回落任何地址）",
              bool(re.search(r'if \[ ! -f "\$(ARK_HOST_ENV_LIB|HOST_ENV)" \]; then\n[^\n]*HOST_ENV[^\n]*唯一出处[^\n]*>&2\n\s*exit 1\n', code)),
              True)
        check(f"{name} 没有 ${{ARK_HOST:-…}} 式的兜底地址", re.search(r"\$\{ARK_(GAME_)?HOST:-[0-9]", code), None)
        check(f"{name} 不再写死 :36163 端口", re.search(r":36163\b|ARK_GAME_MAS_PORT:-", code), None)
    for name in _HOST_ENV_PY:
        text = (MAC / name).read_text(encoding="utf-8")
        check(f"{name} 用 host_env",
              re.search(r"^\s*(?:import host_env|from host_env import)", text, re.M) is not None, True)
        check(f"{name} 没有自带地址的回退类", "class _host_env" in text, False)
        check(f"{name} 不再写死地址", _code_literals(text, he.DEFAULT_GAME_HOST), [])
        check(f"{name} 不再写死 36163", _code_literals(text, "36163"), [])
    hc = (MAC / "lib" / "healthcheck.py").read_text(encoding="utf-8")
    shipped = set(re.findall(r"^(?:from|import) +([a-z_][a-z0-9_]*)", hc, re.M))
    check("winrun.sh --py 会把 host_env.py 随 healthcheck.py 一起送上机（顶格 import）", "host_env" in shipped, True)
    check("……winrun 的那段送模块逻辑还在", "lib/${_m}.py" in (MAC / "winrun.sh").read_text(encoding="utf-8"), True)

    print("\n[Python 脚本真的按 host_env 取值]")
    with _env(ARK_HOST="10.1.2.3", ARK_MAS_PORT="4567", TECHLOG_PROBE=None):
        mas = _load("mas_api_b6", MAC / "mas-api.py")
        check("mas-api.py BASE", (mas.HOST, mas.PORT, mas.BASE), ("10.1.2.3", "4567", "http://10.1.2.3:4567"))
        tl = _load("techlog_b6", MAC / "techlog.py")
        check("techlog.py 探活地址", tl.PROBE, "10.1.2.3:22")
    with _env(ARK_HOST="", ARK_MAS_PORT="oops", TECHLOG_PROBE=None):
        mas = _load("mas_api_b6b", MAC / "mas-api.py")
        check("mas-api.py：空地址、坏端口回落默认", mas.BASE, f"http://{he.DEFAULT_GAME_HOST}:{he.DEFAULT_MAS_PORT}")
    pub = _load("publish_cos_b6", MAC / "publish-cos.py")
    check("publish-cos.py 的 DEFAULT_GAME_HOST 来自 host_env", pub.DEFAULT_GAME_HOST, he.DEFAULT_GAME_HOST)

    print("\n[bash 脚本真的按 host_env 取值（桩 ssh / moonlight，不发任何包）]")
    stub = tmpdir("b6-stub-")
    log = stub / "calls.txt"
    for tool in ("ssh", "scp", "moonlight"):
        fp = stub / tool
        fp.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\nexit 0\n', encoding="utf-8")
        fp.chmod(fp.stat().st_mode | stat.S_IXUSR)
    base_env = {**os.environ, "PATH": f"{stub}:{os.environ.get('PATH', '')}",
                "ARK_CLOCK_OVERRIDE": "2026-11-29T12:00:00+08:00", "ARK_ACTION_LOG": os.devnull,
                "ARK_MOONLIGHT_BIN": str(stub / "moonlight")}
    for host, want in ((None, he.DEFAULT_GAME_HOST), ("127.0.0.9", "127.0.0.9")):
        env = {k: v for k, v in base_env.items() if k != "ARK_HOST"}
        if host is not None:
            env["ARK_HOST"] = host
        log.write_text("", encoding="utf-8")
        r = _run(["bash", str(MAC / "adbdo.sh"), "focus"], env)
        check(f"adbdo.sh（ARK_HOST={host!r}）连 {want}", (r.returncode, f"Administrator@{want}" in log.read_text()),
              (0, True))
        log.write_text("", encoding="utf-8")
        r = _run(["bash", str(MAC / "stream-ins.sh")], env)
        check(f"stream-ins.sh（ARK_HOST={host!r}）串流到 {want}",
              (r.returncode, f"moonlight stream {want} Desktop" in log.read_text()), (0, True))

    print("\n[单独拷走、旁边没有 lib/ 的脚本：大声报错退出，一个包都不发]")
    alone = tmpdir("b6-alone-")
    for script in ("adbdo.sh", "estop.sh", "stream-ins.sh", "mas-api.py", "techlog.py", "publish-cos.py"):
        dst = alone / script
        dst.write_text((MAC / script).read_text(encoding="utf-8"), encoding="utf-8")
        dst.chmod(dst.stat().st_mode | stat.S_IXUSR)
    env = {k: v for k, v in base_env.items() if k not in ("ARK_HOST", "ARK_GAME_HOST", "ARK_MAS_PORT", "TECHLOG_PROBE")}
    for script, args in (("adbdo.sh", ["focus"]), ("estop.sh", ["--list"]), ("stream-ins.sh", [])):
        log.write_text("", encoding="utf-8")
        r = _run(["bash", str(alone / script), *args], env)
        check(f"无 lib/ 的 {script} 退出码 1、说清缺 host_env.sh、没连任何地址",
              (r.returncode, "host_env.sh" in r.stderr and "唯一出处" in r.stderr, log.read_text()), (1, True, ""))
    est = (MAC / "estop.sh").read_text(encoding="utf-8")
    check("estop.sh 的 AUTO-MAS 端口只认 host_env", 'API="http://${HOST}:${ARK_GAME_MAS_PORT}"' in est, True)
    # 独立进程（彻底隔离 sys.path，不含仓库 lib/）导入：同样报错，不给出任何地址
    probe_code = (
        "import importlib.util, sys; p = sys.argv[1]; "
        "spec = importlib.util.spec_from_file_location('sa', p); "
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
        "print(getattr(m, 'BASE', getattr(m, 'PROBE', getattr(m, 'DEFAULT_GAME_HOST', ''))))"
    )
    for py_name in ("mas-api.py", "techlog.py", "publish-cos.py"):
        r = _run([sys.executable, "-B", str(alone / py_name), "--help"], env, timeout=15)
        check(f"无 lib/ 的 {py_name} --help 退出码 1、说清缺 host_env.py",
              (r.returncode, "lib/host_env.py" in r.stderr and "唯一出处" in r.stderr), (1, True))
        r = _run([sys.executable, "-B", "-I", "-c", probe_code, str(alone / py_name)], env, timeout=15)
        check(f"无 lib/ 独立导入 {py_name}：退出码 1、不打印任何地址",
              (r.returncode, r.stdout.strip(), "lib/host_env.py" in r.stderr), (1, "", True))
    pc_env = {**env, "ARK_CLOCK_OVERRIDE": "2026-11-28T08:40:00+08:00"}
    for py_name, args in (("mas-api.py", ["paths"]), ("techlog.py", ["red"])):
        r = _run([sys.executable, "-B", "-I", str(alone / py_name), *args], pc_env, timeout=15)
        check(f"无 lib/ 的 {py_name} 在 08:40 照样先停在缺 host_env.py（什么都不发）",
              (r.returncode, "lib/host_env.py" in r.stderr), (1, True))
        r = _run([sys.executable, "-B", "-I", str(MAC / py_name), *args], pc_env, timeout=15)
        check(f"仓库里的 {py_name} 在 08:40 被断电硬锁拦截 (RC=78)", r.returncode, 78)


if __name__ == "__main__":
    sys.exit(run_parts([_part_d47_watchdog, _part_d48_queue_timeouts, _part_d48_backup_cap,
                        _part_d49_poll_throttle, _part_d49_fetch_retry_and_edges,
                        _part_d50_snapshot, _part_applog_1116_shapes, _part_d50_binding,
                        _part_host_env_values, _part_host_env_wiring]))
