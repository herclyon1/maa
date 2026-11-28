"""Official maintenance window detection and shift deadline handling."""
from __future__ import annotations

# ruff: noqa: PLC0415
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, require, run_parts, tmpdir

_SHARED = (check, fails, fx_dir, require, tmpdir)


def _part_maintenance_deadline():
    import http.server
    import logging
    import threading
    import time
    from datetime import datetime

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import maintenance as M


    class Logs(logging.Handler):
        def __init__(self):
            super().__init__()
            self.recs: list[tuple[int, str]] = []

        def emit(self, record):
            self.recs.append((record.levelno, record.getMessage()))

        def at(self, level):
            return [m for lv, m in self.recs if lv == level]


    logs = Logs()
    M.log.addHandler(logs)
    M.log.setLevel(logging.INFO)

    BIG = "公告".encode() * 34134 + b"ab"      # 204806 bytes of UTF-8
    hits: list[str] = []


    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            hits.append(self.path)
            try:
                if self.path.startswith("/dribble"):
                    # A byte every 0.2 s: each socket read gets data, the whole takes 6 s.
                    self.send_response(200)
                    self.send_header("Content-Length", "30")
                    self.end_headers()
                    for _ in range(30):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.2)
                elif self.path.startswith("/headers"):
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                    for i in range(30):
                        self.wfile.write(f"X-Slow-{i}: 1\r\n".encode())
                        self.wfile.flush()
                        time.sleep(0.2)
                    self.wfile.write(b"Content-Length: 2\r\n\r\nok")
                elif self.path.startswith("/big"):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(BIG)))
                    self.end_headers()
                    self.wfile.write(BIG)
                elif self.path.startswith("/chunked"):
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for part in ("维护", "公告", "x" * 70000):
                        data = part.encode()
                        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
            except OSError:        # the client gave up: that is the point
                pass


    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    BASE = f"http://127.0.0.1:{srv.server_address[1]}"

    slept: list[float] = []
    M._sleep = slept.append
    M.GET_TIMEOUT = 1
    NOW = datetime(2026, 10, 14, 8, 46, tzinfo=SERVER_TZ)


    def only(game, fn):
        """SOURCES with `fn` for `game` and no maintenance for the other two."""
        return {g: (fn if g == game else (lambda now: None)) for g in M.SOURCES}


    def reset():
        M._CACHE.clear()
        logs.recs.clear()
        hits.clear()
        slept.clear()


    def warned():
        return sorted(m.split("（")[0] for m in logs.at(logging.WARNING))


    real_sources = M.SOURCES
    try:
        print("[1. a dribbling body: each try ends at GET_TIMEOUT; then it is a time-out like any other]")
        reset()
        M.SOURCES = only("明日方舟", lambda now: (M._get(BASE + "/dribble"), None)[1])
        failed: list[str] = []
        t0 = time.monotonic()
        got = M.today(NOW, failed=failed)
        took = time.monotonic() - t0
        check(f"two tries of 1 s: took {took:.1f} s (< 4 s; the server takes 6 s a try)", took < 4)
        check("not read: no window, listed as failed", (got, failed), ({}, ["明日方舟"]))
        check("asked twice, a pause between", (len(hits), slept), (2, [M.GET_PAUSE]))
        check("the retry's INFO, as for a socket time-out",
              any(m.startswith("维护公告：" + BASE + "/dribble 没响应") for m in logs.at(logging.INFO)))
        check("today()'s WARNING, the site named", warned(), ["维护公告：明日方舟 官方公告取不到"])

        print("[2. its worker does not hang on]")
        left = ["?"]
        for _ in range(40):       # its body loop ends at the deadline; the server's next byte is 0.2 s away
            left = [t.name for t in threading.enumerate() if t.name.startswith("maintenance-get")]
            if not left:
                break
            time.sleep(0.05)
        check("no read thread left within 2 s", left, [])

        print("[1b. within FAIL_TTL the next today() asks nobody (the cache rules are unchanged)]")
        logs.recs.clear()
        n = len(hits)
        failed = []
        M.today(NOW, failed=failed)
        check("no new request", len(hits), n)
        check("failed again, said at INFO",
              (failed, any("刚才取不到" in m for m in logs.at(logging.INFO)), logs.at(logging.WARNING)),
              (["明日方舟"], True, []))

        print("[3. dribbled headers: cut off at the same time]")
        reset()
        M.GET_ATTEMPTS = 1
        M.SOURCES = only("终末地", lambda now: (M._get(BASE + "/headers"), None)[1])
        failed = []
        t0 = time.monotonic()
        M.today(NOW, failed=failed)
        took = time.monotonic() - t0
        check(f"one try of 1 s: took {took:.1f} s (< 3 s; the server takes 6 s)", took < 3)
        check("listed as failed with the WARNING", (failed, warned()), (["终末地"], ["维护公告：终末地 官方公告取不到"]))

        print("[4. today()'s real reads together stop at TODAY_BUDGET]")
        reset()
        M.TODAY_BUDGET = 2.5
        M.SOURCES = {g: (lambda now: (M._get(BASE + "/dribble"), M._get(BASE + "/dribble"), None)[2])
                     for g in M.SOURCES}
        failed = []
        t0 = time.monotonic()
        M.today(NOW, failed=failed)
        took = time.monotonic() - t0
        check(f"took {took:.1f} s (< 4.5 s; six 1 s reads without the budget)", took < 4.5)
        check("every game failed, each with today()'s WARNING", (sorted(failed), warned()),
              (sorted(M.SOURCES), sorted(f"维护公告：{g} 官方公告取不到" for g in M.SOURCES)))
        check(f"at most three requests made ({len(hits)})", len(hits) <= 3)

        print("[4b. the budget is per today() call: the next one starts afresh]")
        reset()
        M.SOURCES = only("鸣潮", lambda now: (M._get(BASE + "/big"), None)[1])
        failed = []
        M.today(NOW, failed=failed)
        check("read, nothing failed", (failed, len(hits)), ([], 1))

        print("[5. normal answers read whole]")
        M.GET_TIMEOUT = 20
        check("a 200 KB body, byte for byte", M._get(BASE + "/big") == BIG.decode("utf-8"))
        check("a chunked body", M._get(BASE + "/chunked"), "维护公告" + "x" * 70000)
    finally:
        M.SOURCES = real_sources
        srv.shutdown()

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))
    sys.exit(1 if fails else 0)


def _part_maintenance_main():
    """三家停服维护公告解析——夹具是 2026-09-02/03 从官网原样抓的页面。"""
    import json
    from datetime import datetime, timedelta

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ark_relay.features import maintenance as M
    from ark_relay.core.config import SERVER_TZ, USER_TZ

    FX = fx_dir(Path(__file__), "fixtures") / "maint"

    from ark_relay.features import banners as B

    FXT = FX.parent
    JSON_FX = {B._AK_NEWS_API.format(cat="ANNOUNCEMENT", page=1): FX / "ak_announcement_p1.json",
               B._AK_POST.format(cid="5102"): FX / "ak_5102.json",
               B._EF_CMS_LIST.format(page=1): FX / "ef_list_p1.json",
               B._EF_CMS_POST.format(cid="1164"): FX / "ef_1164.json",
               B._WW_SITE_ARTICLES: FXT / "wuwa_site_articles_2026-09-12.json",
               B._WW_SITE_ARTICLE.format(id="5282"): FXT / "wuwa_site_article_5282.json",
               M._WW_NOTICE: FX / "ww_notice.json"}
    asked = []


    def fake_get(url):
        asked.append(url)
        f = JSON_FX.get(url)
        if not f:
            raise KeyError(url)
        return f.read_text(encoding="utf-8", errors="replace")

    now = datetime(2026, 9, 3, 0, 30, tzinfo=SERVER_TZ)
    ak = M.arknights_window(now, get=fake_get)
    check("方舟：09-04 06:00–12:00", (ak[0].strftime("%m-%d %H:%M"), ak[1].strftime("%H:%M")) if ak else None, ("09-04 06:00", "12:00"))
    check("方舟：公告标题进证据", "[明日方舟]09月04日06:00版本更新停机维护公告" in ak[2], True)
    check("方舟：只读公告页的列表和那一帖（接口）", [u for u in asked if "hypergryph" in u],
          [B._AK_NEWS_API.format(cat="ANNOUNCEMENT", page=1), B._AK_POST.format(cid="5102")])
    ef = M.endfield_window(now, get=fake_get)
    check("终末地：09-02 06:00–12:00", (ef[0].strftime("%m-%d %H:%M"), ef[1].strftime("%H:%M")) if ef else None, ("09-02 06:00", "12:00"))
    check("终末地：取的是预告帖 1164", ef[2], "官方公告：「雪凇幽梦」版本预下载与更新预告（09-02 06:00–12:00）")
    check("方舟：旧网页正文与接口正文窗口一致",
          M._AK_BODY.search(M._text((FX / "ak_5102.html").read_text(encoding="utf-8", errors="replace"))).groups(),
          M._AK_BODY.search(B.ak_post_text(fake_get, "5102")).groups())
    check("终末地：旧网页正文与接口正文窗口一致",
          M._EF_BODY.search(M._text((FX / "ef_1164.html").read_text(encoding="utf-8", errors="replace"))).groups(),
          M._EF_BODY.search(B._ef_cms_text(json.loads(fake_get(B._EF_CMS_POST.format(cid="1164")))["data"]["data"])).groups())
    # A reply that is not code 0 is a failure, never "no maintenance".
    bad_code = lambda u: '{"code":1,"msg":"x"}'  # noqa: E731
    for name, fn in (("方舟", M.arknights_window), ("终末地", M.endfield_window)):
        try:
            fn(now, get=bad_code)
            check(f"{name}：code 不是 0 要报错", "没报错", "报错")
        except ValueError:
            check(f"{name}：code 不是 0 要报错", "报错", "报错")

    asked.clear()
    ww_pre = M.wuwa_window(datetime(2026, 8, 15, 9, 0, tzinfo=SERVER_TZ), get=fake_get)
    check("鸣潮：官网维护预告提前一周给出 08-20 04:00–11:00",
          (ww_pre[0].strftime("%m-%d %H:%M"), ww_pre[1].strftime("%H:%M"), ww_pre[2]) if ww_pre else None,
          ("08-20 04:00", "11:00", "官方公告：《鸣潮》3.6版本更新维护预告（08-20 04:00–11:00）"))
    check("鸣潮：有预告就不读游戏内公告", M._WW_NOTICE in asked, False)
    check("鸣潮：维护当天照样是预告的窗口",
          M.wuwa_window(datetime(2026, 8, 20, 8, 0, tzinfo=SERVER_TZ), get=fake_get)[0].strftime("%m-%d %H:%M"), "08-20 04:00")
    asked.clear()
    ww = M.wuwa_window(now, get=fake_get)
    check("鸣潮：08-20 04:00–11:00", (ww[0].strftime("%m-%d %H:%M"), ww[1].strftime("%H:%M")) if ww else None, ("08-20 04:00", "11:00"))
    check("鸣潮：预告的窗口过了，读游戏内公告", M._WW_NOTICE in asked, True)
    src = {"明日方舟": lambda n: ak, "终末地": lambda n: ef, "鸣潮": lambda n: ww}
    check("09-04 当天：只有方舟在维护", list(M.today(datetime(2026, 9, 4, 8, 46, tzinfo=SERVER_TZ), sources=src)), ["明日方舟"])
    check("09-02 当天：只有终末地", list(M.today(datetime(2026, 9, 2, 8, 46, tzinfo=SERVER_TZ), sources=src)), ["终末地"])
    check("09-03：谁都不维护", M.today(datetime(2026, 9, 3, 8, 46, tzinfo=SERVER_TZ), sources=src), {})
    bad = {"明日方舟": lambda n: (_ for _ in ()).throw(OSError("net"))}
    check("取不到就当没有，不炸", M.today(now, sources=bad), {})
    failed = []
    M.today(now, sources={**bad, "终末地": lambda n: None}, failed=failed)
    check("取不到的记进 failed，读到了没有的不记", failed, ["明日方舟"])
    from ark_relay.core import plan as P
    from datetime import date

    _real_today = M.today
    M.today = lambda at, failed=None: {"明日方舟": ak}
    lines = P.maintenance_lines(date(2026, 9, 4))
    check("维护当天出一行", len(lines), 1)
    check("点名游戏", "明日方舟" in lines[0], True)
    check("写清窗口（手机的东京时间）", "09-04 07:00–13:00" in lines[0], True)
    check("说清这一班不跑它", "这一班先跳过它" in lines[0], True)
    check("说清跑完就更新它", "跑完就更新它" in lines[0], True)
    check("说清开服后补跑", "13:00 开服后单独补跑" in lines[0], True)
    check("不用「队列」「客户端」这些词", "队列" in lines[0] or "客户端" in lines[0], False)
    # tomorrow 07:00 on the phone's clock (06:00 on the machine's), whatever the hour the test runs
    _tmw = (datetime.now(tz=USER_TZ).replace(hour=7, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(SERVER_TZ)
    M.today = lambda at, failed=None: {"终末地": (_tmw, _tmw.replace(hour=12), "test")}
    check("明天的窗口写「明天」", "终末地 明天 07:00–13:00 停服维护" in P.maintenance_lines(_tmw.date())[0], True)
    M.today = lambda at, failed=None: {"明日方舟": ak}

    M.today = lambda at, failed=None: {"明日方舟": ak, "终末地": ef}
    check("两家维护就出两行", len(P.maintenance_lines(date(2026, 9, 4))), 2)

    M.today = lambda at, failed=None: {}
    check("没人维护就一行都不出", P.maintenance_lines(date(2026, 9, 3)), [])

    M.today = lambda at, failed=None: (_ for _ in ()).throw(OSError("net"))
    check("取不到公告时安静返回空，不许把明日安排带走", P.maintenance_lines(date(2026, 9, 4)), [])


    def _unread(at, failed=None):
        failed.extend(["终末地", "终末地"])
        return {"明日方舟": ak}


    M.today = _unread
    lines = P.maintenance_lines(date(2026, 9, 4))
    check("白名单日报省略未读到的维护公告，不塞「没读到」警告",
          [ln for ln in lines if "没读到" in ln], [])
    check("读到的维护照旧一行", sum("停服维护：" in ln for ln in lines), 1)
    M.today = _real_today


def _part_maintenance_cache():  # noqa: C901
    """The official maintenance bulletins: one retry, a cache, one WARNING per real failure."""
    import logging
    import tempfile
    import time
    import types
    import urllib.error
    import urllib.request
    from datetime import datetime

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ark_relay.features import errwatch
    from ark_relay.features import maintenance as M
    from ark_relay.core.config import SERVER_TZ


    class Logs(logging.Handler):
        def __init__(self):
            super().__init__()
            self.recs: list[tuple[int, str]] = []

        def emit(self, record):
            self.recs.append((record.levelno, record.getMessage()))
            self.marked = getattr(self, "marked", [])
            if record.levelno >= logging.WARNING:
                self.marked.append(False)

        def warnings(self):
            return [m for lv, m in self.recs if lv >= logging.WARNING]


    class Pushes:
        def __init__(self):
            self.sent = []

        def send(self, title, body, **k):
            self.sent.append((title, body))
            return []


    STATE = Path(tempfile.mkdtemp(prefix="maint-cache-"))
    PUSHES = Pushes()
    WATCH = errwatch.ErrorKindAlert(PUSHES, state_dir=STATE, known={}, pace=0, retry=(0.05,))


    def pushed(want=0, secs=3.0):
        """What errwatch pushed to the group from M.log's records so far."""
        end = time.time() + secs
        while time.time() < end and (WATCH.pending() or len(PUSHES.sent) < want):
            time.sleep(0.02)
        time.sleep(0.1)
        return [b for _, b in PUSHES.sent]


    logs = Logs()
    M.log.addHandler(logs)
    M.log.addHandler(WATCH)
    M.log.setLevel(logging.DEBUG)
    M.log.propagate = False


    class Resp:
        def __init__(self, body: bytes):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.body


    def net(*answers):
        calls = []
        queue = list(answers)

        def urlopen(req, timeout=None):
            calls.append(req.full_url)
            nxt = queue.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return Resp(nxt)
        M.urllib = types.SimpleNamespace(request=types.SimpleNamespace(Request=urllib.request.Request,
                                                                       urlopen=urlopen),
                                         error=urllib.error)
        return calls


    slept: list = []
    M._sleep = slept.append

    print("[_get：没响应就停一下再试一次；答了话（HTTP 错误）不重试]")
    try:
        logs.recs.clear()
        logs.marked = []
        calls = net(urllib.error.URLError("timed out"), "公告".encode())
        check("第一次超时、第二次读到", M._get("https://ak.hypergryph.com/news"), "公告")
        check("……一共问了两次", len(calls), 2)
        check("……中间停了一下", slept, [getattr(M, "GET_PAUSE", None)])
        check("transient retry succeeded: logged INFO only (not WARNING, not daily report)",
              (logs.warnings(), any(lv == logging.INFO and m.startswith("停服维护公告的官网第一次没响应")
                                    for lv, m in logs.recs)),
              ([], True))
        check("... not pushed", pushed(), [])
        section = errwatch.daily_section(STATE, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
        check("... not in errkinds / daily report",
              ("停服维护公告的官网第一次没响应" in section, "只进日报" in section), (False, False))
        logs.recs.clear()
        logs.marked = []
        calls = net(urllib.error.HTTPError("https://x", 404, "nf", {}, None))
        try:
            M._get("https://x")
            raised = False
        except urllib.error.HTTPError:
            raised = True
        check("404：直接报，不重试", (raised, len(calls)), (True, 1))
        # relay-opt-round3-1108 O-03: a gateway's 503 is the network in front of the site.
        logs.recs.clear()
        logs.marked = []
        slept.clear()
        calls = net(urllib.error.HTTPError("https://x", 503, "busy", {}, None), "公告".encode())
        check("网关 503：停一下再试一次，取到了", (M._get("https://x"), len(calls), slept), ("公告", 2, [M.GET_PAUSE]))
        check("……瞬态 503 重试成功仅记 INFO，第二行写着回了 503",
              (logs.warnings(), any(lv == logging.INFO and "回了 503" in m for lv, m in logs.recs)),
              ([], True))
        calls = net(urllib.error.HTTPError("https://x", 503, "busy", {}, None),
                    urllib.error.HTTPError("https://x", 503, "busy", {}, None))
        try:
            M._get("https://x")
            raised = False
        except urllib.error.HTTPError:
            raised = True
        check("两次都 503：报出来", (raised, len(calls)), (True, 2))
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ _get: {type(exc).__name__}: {exc}")
        fails.append("_get")

    print("\n[today：官方三家走缓存，一次真失败一条 WARNING]")
    NOW = datetime(2026, 10, 2, 23, 5, tzinfo=SERVER_TZ)
    WIN = (datetime(2026, 10, 2, 6, 0, tzinfo=SERVER_TZ), datetime(2026, 10, 2, 12, 0, tzinfo=SERVER_TZ), "官方公告")
    asked = {"明日方舟": 0, "终末地": 0, "鸣潮": 0}


    def ak(now):
        asked["明日方舟"] += 1
        raise urllib.error.URLError("timed out")


    def ef(now):
        asked["终末地"] += 1
        return WIN


    def ww(now):
        asked["鸣潮"] += 1
        return None


    saved = dict(M.SOURCES)
    M.SOURCES.update({"明日方舟": ak, "终末地": ef, "鸣潮": ww})
    getattr(M, "_CACHE", {}).clear()
    try:
        logs.recs.clear()
        failed: list = []
        check("第一次：终末地今天维护，方舟取不到", (list(M.today(NOW, failed=failed)), failed), (["终末地"], ["明日方舟"]))
        check("……方舟那次是一条 WARNING，说清是哪家官网",
              [("明日方舟" in m and "ak.hypergryph.com" in m) for m in logs.warnings()], [True])
        check("... not marked recovered, so it reached the group",
              (logs.marked[-1:], len(pushed(1))), ([False], 1))
        logs.recs.clear()
        for _ in range(5):        # five more state pushes in the next minutes
            failed = []
            M.today(NOW, failed=failed)
        check("再推五次状态：三家一个都不再去问", asked, {"明日方舟": 1, "终末地": 1, "鸣潮": 1})
        check("……方舟仍算取不到（调用方照样知道不知道）", failed, ["明日方舟"])
        check("……不再多记 WARNING（10-02 晚每推一次状态就是一条）", logs.warnings(), [])
        # the failure has aged past FAIL_TTL, the good reads have not
        for k in ("明日方舟",):
            k = (k, NOW.astimezone(SERVER_TZ).date())
            at, got = M._CACHE[k]
            M._CACHE[k] = (at - M.FAIL_TTL - 1, got)
        logs.recs.clear()
        M.today(NOW)
        check("失败过了 FAIL_TTL：方舟再去问一次，读到的两家还用缓存",
              asked, {"明日方舟": 2, "终末地": 1, "鸣潮": 1})
        check("……这次又是真失败：一条 WARNING", len(logs.warnings()), 1)
        for k in ("终末地", "鸣潮"):
            k = (k, NOW.astimezone(SERVER_TZ).date())
            at, got = M._CACHE[k]
            M._CACHE[k] = (at - M.OK_TTL - 1, got)
        M.today(NOW)
        check("读到的过了 OK_TTL：再去问", (asked["终末地"], asked["鸣潮"]), (2, 2))
        src = {"明日方舟": ak}
        before = asked["明日方舟"]
        M.today(NOW, sources=src)
        M.today(NOW, sources=src)
        check("给了 sources 就照给的读，不走缓存", asked["明日方舟"] - before, 2)
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ today: {type(exc).__name__}: {exc}")
        fails.append("today")
    finally:
        M.SOURCES.clear()
        M.SOURCES.update(saved)

    print("\n[缓存按问的是哪一天分开：先问明天（开机推手机状态）再问今天（开机查更新），今天的鸣潮维护照样看得到]")
    from datetime import timedelta
    TODAY = datetime(2026, 9, 30, 8, 45, tzinfo=SERVER_TZ)
    WIN = (datetime(2026, 9, 30, 4, 0, tzinfo=SERVER_TZ), datetime(2026, 9, 30, 11, 0, tzinfo=SERVER_TZ))
    saved = dict(M.SOURCES)
    M.SOURCES.clear()
    M.SOURCES["鸣潮"] = lambda now: WIN if WIN[1] >= now else None
    M._CACHE.clear()
    try:
        check("问明天：没有", M.today(TODAY + timedelta(days=1)), {})
        check("接着问今天：今天 04:00–11:00 停服维护", M.today(TODAY), {"鸣潮": WIN})
    finally:
        M.SOURCES.clear()
        M.SOURCES.update(saved)
        M._CACHE.clear()

    print("\n" + ("FAILED: " + "; ".join(fails) if fails else "all checks passed"))


def _part_maintenance_mark_every_script():
    """A failure inside an official maintenance window is marked for every script, on
the ledger and in the persisted hold, and its re-run is registered.
    """
    import os
    from datetime import datetime, timedelta


    TMP = tmpdir()
    os.environ.update(ARK_STATE_DIR=str(TMP / "state"), ARK_HISTORY_DIR=str(TMP / "history"),
                      ARK_AUTOMAS_DIR=str(TMP / "nowhere"), ARK_MAAEND_DIR="", SERVERCHAN_KEY="",
                      ARK_LLM_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    from ark_relay.core import engine as eng_mod
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.features import handle
    from ark_relay.features import gameupdate
    from ark_relay.features import collect_retry


    class Notes:
        def __init__(self):
            self.sent = []

        def send(self, title, body="", **kw):
            self.sent.append((title, body))
            return []


    class Src:
        def fetch(self, seen):
            return []


    handle._ship_evidence = lambda eng, rec: ""
    handle._hand_started = lambda eng, rec: ""
    handle._weekly_gates = lambda eng, rec: None
    handle._archive_okww_evidence = lambda eng, rec: None
    collect_retry.restore_master = lambda cfg: ""


    def build(state_dir):
        cfg = Config()
        cfg.state_dir = state_dir
        cfg.maaend_dir = None
        e = eng_mod.Engine(cfg, source=Src(), state=State(state_dir), notifier=Notes())
        e._scripts_running = lambda: False
        e._script_running = lambda name: False
        return e


    EVENING = datetime(2026, 10, 12, 21, 30, 5, tzinfo=SERVER_TZ)
    WHY = "官方公告：10-12 21:00–23:00 终末地停服维护"

    print("[MaaEnd fails inside the maintenance window]")
    state = TMP / "s1"
    state.mkdir()
    gameupdate.save_windows(state, {"终末地": (EVENING - timedelta(minutes=30), EVENING + timedelta(hours=1, minutes=30), WHY)})
    e = build(state)
    rec = RunRecord(run_id="2026-10-12/endfield/MaaEnd-17-30-05", script="MaaEnd", user="endfield",
                    started=EVENING, finished=EVENING + timedelta(minutes=3), ok=False,
                    failed_tasks=["协议空间"], raw={})
    handle._handle(e, rec)
    row = next(x for x in e.state.read_ledger("2026-10-12") if x["run_id"] == rec.run_id)
    check("the ledger line carries the mark", (row.get("raw") or {}).get("maintenance"), WHY)
    held = State(state).load_pending().get("pending") or []
    check("the persisted hold carries it (survives a restart)",
          [(p.get("raw") or {}).get("maintenance") for p in held], [WHY])
    check("the game is registered for the re-run", "终末地" in gameupdate.pending(state), True)
    check("needs_rerun reads it from the ledger",
          gameupdate.needs_rerun(state, EVENING + timedelta(hours=2), "MaaEnd"), True)

    print("\n[MAA fails inside the maintenance window (pushed at once as the update day)]")
    # Review of 308e21b3: the alarm says the evening shift runs it again, so it is not
    # booked ⏸ nor re-run by the relay (the mark is for scheduled runs being held).
    state = TMP / "s2"
    state.mkdir()
    gameupdate.save_windows(state, {"明日方舟": (EVENING - timedelta(minutes=30), EVENING + timedelta(hours=1), "明日方舟停服维护")})
    e = build(state)
    rec = RunRecord(run_id="2026-10-12/arknights/MAA-17-30-05", script="MAA", user="arknights",
                    started=EVENING, finished=EVENING + timedelta(minutes=1), ok=False,
                    failed_tasks=["MAA 在完成任务前中止"], raw={})
    handle._handle(e, rec)
    row = next(x for x in e.state.read_ledger("2026-10-12") if x["run_id"] == rec.run_id)
    check("pushed as the update day", [t for t, _ in e.notifier.sent][-1:], [texts.failed("MAA")])
    check("MAA's ledger line has no maintenance mark", (row.get("raw") or {}).get("maintenance"), None)
    check("明日方舟 is not registered for a relay re-run", "明日方舟" in gameupdate.pending(state), False)
    check("needs_rerun stays false", gameupdate.needs_rerun(state, EVENING + timedelta(hours=2), "MAA"), False)

    print("\n[a hand-started MaaEnd failure inside the window: pushed, not marked, not re-run]")
    state = TMP / "s4"
    state.mkdir()
    gameupdate.save_windows(state, {"终末地": (EVENING - timedelta(minutes=30), EVENING + timedelta(hours=1, minutes=30), WHY)})
    e = build(state)
    rec = RunRecord(run_id="2026-10-12/endfield/MaaEnd-17-35-00", script="MaaEnd", user="endfield",
                    started=EVENING + timedelta(minutes=5), finished=EVENING + timedelta(minutes=8), ok=False,
                    failed_tasks=["协议空间"], raw={})
    handle._hand_started = lambda eng, r: "task-hand"
    handle._handle(e, rec)
    handle._hand_started = lambda eng, r: ""
    row = next(x for x in e.state.read_ledger("2026-10-12") if x["run_id"] == rec.run_id)
    # Held until its task's later attempts decide (handle._hold_hand_started), then pushed
    # by the flush - not through its maintenance branch (no 进不了游戏 / re-run for it).
    check("the persisted hold has no maintenance mark",
          [(p.get("raw") or {}).get("maintenance") for p in State(state).load_pending().get("pending") or []], [None])
    e._flush_pending()
    check("pushed once the task's attempts are over", len(e.notifier.sent), 1)
    check("no maintenance mark on its ledger line", (row.get("raw") or {}).get("maintenance"), None)
    check("终末地 is not registered for a relay re-run", "终末地" in gameupdate.pending(state), False)
    check("needs_rerun stays false", gameupdate.needs_rerun(state, EVENING + timedelta(hours=2), "MaaEnd"), False)

    print("\n[a MaaEnd update restart held inside the window keeps the mark]")
    state = TMP / "s5"
    state.mkdir()
    gameupdate.save_windows(state, {"终末地": (EVENING - timedelta(minutes=30), EVENING + timedelta(hours=1, minutes=30), WHY)})
    e = build(state)
    rec = RunRecord(run_id="2026-10-12/endfield/MaaEnd-17-40-00", script="MaaEnd", user="endfield",
                    started=EVENING + timedelta(minutes=10), finished=EVENING + timedelta(minutes=11), ok=False,
                    failed_tasks=["协议空间"], raw={"maaend_update_restart": "v1.2.3"})
    handle._handle(e, rec)
    row = next(x for x in e.state.read_ledger("2026-10-12") if x["run_id"] == rec.run_id)
    check("held", (rec.script, rec.user) in e._pending, True)
    check("the ledger line carries the mark", (row.get("raw") or {}).get("maintenance"), WHY)
    held = State(state).load_pending().get("pending") or []
    check("the persisted hold carries it", [(p.get("raw") or {}).get("maintenance") for p in held], [WHY])
    check("终末地 is registered for the re-run", "终末地" in gameupdate.pending(state), True)

    print("\n[the 「进不了游戏」 text states the real threshold]")
    state = TMP / "s3"
    state.mkdir()
    e = build(state)
    rec = RunRecord(run_id="2026-10-12/endfield/MaaEnd-06-04-00", script="MaaEnd", user="endfield",
                    started=EVENING - timedelta(hours=11), finished=EVENING - timedelta(hours=11) + timedelta(minutes=2),
                    ok=False, failed_tasks=["协议空间"],
                    raw={"maaend_unreachable": True, "maaend_unreachable_why": "官方公告：今天版本更新"})
    e._pending[(rec.script, rec.user)] = rec
    e._flush_pending()
    body = "\n".join(b for _, b in e.notifier.sent)
    check("says 30 seconds", "30 秒内失败" in body, True)
    check("never 20 seconds", "20 秒" in body, False)

    print(f"\n{'all passed' if not fails else f'{len(fails)} failed: {fails}'}")


def _part_cdn_ip_rotation():
    """#196: pinned broken CDN edge IP resetting mid-body rotates to another resolved IP on retry."""
    import http.server
    import logging
    import socket
    import struct
    import threading
    import urllib.request

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from ark_relay.core import notify as N
    from ark_relay.features import banners as B
    from ark_relay.features import maintenance as M

    seen_hosts: list[str] = []

    class GoodHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            seen_hosts.append(self.headers.get("Host", ""))
            if self.path == "/bulletin":
                body = ('{"data":{"list":[{"title":"「测试」版本更新说明","header":"「测试」版本更新说明","startAt":1795658400}]}}'
                        .encode("utf-8"))
            elif self.path.startswith("/skland"):
                body = b'{"code":0,"data":{"ok":true,"msg":"healthy"}}'
            else:
                body = b'{"ok":true,"msg":"healthy"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class ResetHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            # Reproduces 36.189.209.129: sends headers + partial body, then TCP RST (SO_LINGER 1,0).
            self.send_response(200)
            self.send_header("Content-Length", "156354")
            self.end_headers()
            self.wfile.write(b"partial")
            self.wfile.flush()
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.connection.close()

    good_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GoodHandler)
    bad_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResetHandler)
    good_srv.daemon_threads = bad_srv.daemon_threads = True
    threading.Thread(target=good_srv.serve_forever, daemon=True).start()
    threading.Thread(target=bad_srv.serve_forever, daemon=True).start()
    good_port = good_srv.server_address[1]
    bad_port = bad_srv.server_address[1]

    real_create = socket.create_connection
    real_resolve = N.resolve_ips
    real_sleep_m = M._sleep
    real_pause_b = B._pause
    real_attempts = M.GET_ATTEMPTS
    real_timeout = M.GET_TIMEOUT
    targets: list[str] = []
    dns_map: dict[str, list[str]] = {}

    def fake_create(addr, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
        host, port = addr
        targets.append(host)
        if host in ("cdn-test.ak.hypergryph.com", "203.0.113.1", "203.0.113.2"):
            return real_create(("127.0.0.1", bad_port), timeout, source_address)
        if host == "203.0.113.9":
            return real_create(("127.0.0.1", good_port), timeout, source_address)
        return real_create(addr, timeout, source_address)

    class Logs(logging.Handler):
        def __init__(self):
            super().__init__()
            self.recs: list[tuple[int, str, bool]] = []

        def emit(self, record):
            self.recs.append((record.levelno, record.getMessage(), False))

    logs = Logs()
    M.log.addHandler(logs)
    M.log.setLevel(logging.INFO)
    try:
        print("[1. open_pinned keeps Host header while connecting TCP to pinned IP]")
        req = urllib.request.Request(f"http://cdn-test.ak.hypergryph.com:{good_port}/notice", headers={"User-Agent": "t"})
        with N.open_pinned(req, 5, pin_ip="127.0.0.1") as r:
            body = r.read().decode("utf-8")
        check("open_pinned returned body", '"healthy"' in body, True)
        check("Host header kept original domain", seen_hosts[-1], f"cdn-test.ak.hypergryph.com:{good_port}")

        print("[2. maintenance._get rotates away from resetting edge IP (2-IP pool)]")
        socket.create_connection = fake_create
        N.resolve_ips = lambda u: list(dns_map.get(u, []))
        M._sleep = lambda s: None
        B._pause = lambda s: None
        M.GET_ATTEMPTS = 2
        M.GET_TIMEOUT = 5
        url = f"http://cdn-test.ak.hypergryph.com:{good_port}/zh-Hans.json"
        dns_map[url] = ["203.0.113.1", "203.0.113.9"]
        targets.clear()
        logs.recs.clear()
        got = M._get(url)
        check("recovered via healthy 2nd IP", '"healthy"' in got, True)
        check("rotated from hostname to 2nd IP", targets, ["cdn-test.ak.hypergryph.com", "203.0.113.9"])
        warns = [m for lv, m, _ in logs.recs if lv >= logging.WARNING]
        infos = [m for lv, m, _ in logs.recs if lv == logging.INFO and m.startswith("停服维护公告的官网第一次没响应")]
        check("single transient retry logs INFO only (zero WARNING)", (len(warns), len(infos)), (0, 1))

        print("[3. maintenance._get rotates across 3 IPs when 2 nodes are broken simultaneously]")
        dns_map[url] = ["203.0.113.1", "203.0.113.2", "203.0.113.9"]
        targets.clear()
        got3 = M._get(url)
        check("3-IP rotation succeeded on 3rd IP", '"healthy"' in got3, True)
        check("tried bad1 -> bad2 -> good", targets, ["cdn-test.ak.hypergryph.com", "203.0.113.2", "203.0.113.9"])

        print("[4. GET_ATTEMPTS=1 still stops after 1 try even on multi-IP host]")
        M.GET_ATTEMPTS = 1
        targets.clear()
        try:
            M._get(url)
            stopped = False
        except Exception:  # noqa: BLE001
            stopped = True
        check("GET_ATTEMPTS=1 raised after 1 try", (stopped, len(targets)), (True, 1))

        print("[5. banners._read rotates away from resetting edge IP]")
        M.GET_ATTEMPTS = 2
        targets.clear()
        req2 = urllib.request.Request(url, headers={"User-Agent": "t"})
        raw_b = B._read(req2, url, None, 5)
        check("banners._read recovered via 3rd IP", b'"healthy"' in raw_b, True)
        check("banners._read tried bad1 -> bad2 -> good", targets, ["cdn-test.ak.hypergryph.com", "203.0.113.2", "203.0.113.9"])

        print("[6. maintenance.update_hint rotates away from resetting edge IP]")
        from datetime import datetime
        from ark_relay.core import skland
        from ark_relay.core.config import SERVER_TZ
        from ark_relay.features import needtable as NT

        real_url = M._URL
        real_nsleep = N._sleep
        real_sksleep = skland._sleep
        real_nt_zonai = NT.ZONAI
        real_nt_sleep = NT.time.sleep
        try:
            N._sleep = lambda s: None
            skland._sleep = lambda s: None
            NT.time.sleep = lambda s: None
            burl = f"http://cdn-test.ak.hypergryph.com:{good_port}/bulletin"
            dns_map[burl] = ["203.0.113.1", "203.0.113.2", "203.0.113.9"]
            M._URL = burl
            targets.clear()
            hint = M.update_hint(datetime(2026, 11, 26, 9, 0, tzinfo=SERVER_TZ), strict=True)
            check("update_hint recovered via 3rd IP", "「测试」版本更新" in hint, True)
            check("update_hint tried bad1 -> bad2 -> good", targets, ["cdn-test.ak.hypergryph.com", "203.0.113.2", "203.0.113.9"])

            print("[7. skland._open rotates away from resetting edge IP]")
            surl = f"http://cdn-test.ak.hypergryph.com:{good_port}/skland/card"
            dns_map[surl] = ["203.0.113.1", "203.0.113.2", "203.0.113.9"]
            targets.clear()
            got_sk = skland._get(surl, {"User-Agent": "t"})
            check("skland._get recovered via 3rd IP", (got_sk.get("data") or {}).get("msg"), "healthy")
            check("skland._get tried bad1 -> bad2 -> good", targets, ["cdn-test.ak.hypergryph.com", "203.0.113.2", "203.0.113.9"])

            print("[8. needtable.RulesSource.get rotates away from resetting edge IP]")
            NT.ZONAI = f"http://cdn-test.ak.hypergryph.com:{good_port}"
            nurl = f"{NT.ZONAI}/skland/rules"
            dns_map[nurl] = ["203.0.113.1", "203.0.113.2", "203.0.113.9"]
            src = NT.RulesSource.__new__(NT.RulesSource)
            src.offline, src.save, src._memo = None, None, {}
            src.skland = skland
            src.cred = skland.Cred(cred="c", token="t", userId="u", dId="d")
            targets.clear()
            got_nt = src.get("rot-test", "/skland/rules")
            check("RulesSource.get recovered via 3rd IP", got_nt.get("msg"), "healthy")
            check("RulesSource.get tried bad1 -> bad2 -> good", targets, ["cdn-test.ak.hypergryph.com", "203.0.113.2", "203.0.113.9"])
        finally:
            M._URL = real_url
            N._sleep = real_nsleep
            skland._sleep = real_sksleep
            NT.ZONAI = real_nt_zonai
            NT.time.sleep = real_nt_sleep
    finally:
        socket.create_connection = real_create
        N.resolve_ips = real_resolve
        M._sleep = real_sleep_m
        B._pause = real_pause_b
        M.GET_ATTEMPTS = real_attempts
        M.GET_TIMEOUT = real_timeout
        M.log.removeHandler(logs)
        good_srv.shutdown()
        bad_srv.shutdown()


if __name__ == "__main__":
    sys.exit(run_parts([_part_maintenance_deadline, _part_maintenance_main, _part_maintenance_cache,
                        _part_maintenance_mark_every_script, _part_cdn_ip_rotation]))
