"""Auto-makeup retries, Endfield gathering retries, hand-started tracking, and OSS/pre-audit guards."""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast, copy, functools, gzip, http.server, io, json, logging, os, shutil, sqlite3, ssl, subprocess as _real_sub, sys, threading, time, types, urllib.error, urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from _fakes import Grab as _Messages, Lines, Notes as _N, Notes2 as _Notes2, _Lines, _LogGrab, _NoSource as _NoSrc, _Notifier, _resp, _stub_win32  # noqa: E402
from _parts import check, fx_dir, run_parts, tmpdir, write_mas_yaml  # noqa: E402

_fx = lambda *p: fx_dir(HERE, "fixtures").joinpath(*p)


def _write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text, encoding="utf-8"); return p


def _env(tmp, **extra):
    os.environ.update(ARK_HISTORY_DIR=str(tmp / "history"), ARK_STATE_DIR=str(tmp / "state"), SERVERCHAN_KEY="",
                      WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="", **extra)


def _engine(notifier, idle=True, **cfg_set):
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    cfg = Config(); cfg.state_dir = tmpdir()
    for k, v in cfg_set.items(): setattr(cfg, k, v)
    e = eng_mod.Engine(cfg, source=_NoSrc(), state=State(cfg.state_dir), notifier=notifier); e._scripts_running = lambda: False
    if idle: e._script_running = lambda n: False; e._unfinished_queues = lambda n, es: []; e._deferred_update_busy = lambda: False
    return e


@contextmanager
def _swap(obj, **attrs):
    old = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items(): setattr(obj, k, v)
    try: yield obj
    finally:
        for k, v in old.items(): setattr(obj, k, v)


@contextmanager
def _cap(logger, cls=_Messages, level=None):
    h, ol = cls(), logger.level; logger.addHandler(h)
    if level is not None: logger.setLevel(level)
    try: yield h
    finally:
        logger.removeHandler(h)
        if level is not None: logger.setLevel(ol)


def _failures(sd, before):
    if before: _write(sd / "collect-retry" / "failures.json", json.dumps(before))
    return sd


def _cr_eng(sd, maaend=None, hist=None, ledger=(), sent=None):
    ns, sent = types.SimpleNamespace, ([] if sent is None else sent)
    return ns(cfg=ns(state_dir=sd, maaend_dir=str(maaend or sd), history_dir=str(hist or sd), automas_dir=None),
              state=ns(read_ledger=lambda d: [dict(x) for x in ledger], mark_incomplete=lambda *a: True, clear_incomplete_items=lambda *a: True),
              notifier=ns(send=lambda t, b, **kw: sent.append((t, b, kw.get("alert", False))) or []), _scripts_running=lambda: False)


def _okww_zh(po_text):
    from ark_relay.core import plan
    po = _write(tmpdir("polib-plan-") / "data" / "apps" / "ok-ww" / "working" / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.po", po_text)
    with _swap(plan, _OKWW_PO_CACHE={}): return plan._okww_zh(po.parents[7])


def _kuro(get_data, refresh, seen=None, server="76402e"):
    def op(req, timeout=10):
        if seen is not None: seen.append(req.full_url)
        if req.full_url.endswith("/gamer/role/list"): return _resp({"success": True, "code": 200, "data": [{"gameId": 3, "roleId": "1001", "serverId": server}]})
        if req.full_url.endswith("/gamer/widget/game3/getData"): return _resp({"success": True, "code": 200, "data": dict(get_data)})
        if req.full_url.endswith("/gamer/widget/game3/refresh"):
            if refresh is None: raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
            return _resp({"success": True, "code": 200, "data": dict(refresh)})
        raise AssertionError(req.full_url)
    return op


def _act_eng(sd):
    ns = types.SimpleNamespace
    return ns(cfg=ns(kurobbs_did="d", kurobbs_token="t", state_dir=sd, automas_dir=None), notifier=ns(send_group=lambda *a, **k: []))


def _part_collect_history_db_and_main():
    """v5.8 history.db scan/B-01/B-07, per-route collect_retry, silent-failure guards, and retried_notes."""
    from ark_relay.core import collector, ledger as core, texts as _texts
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import route_of as _route_of
    from ark_relay.features import collect_retry as cr, makeup, outcome, report as _report

    FX58, BJ, root = _fx("automas-58-history-2026-10-28"), timezone(timedelta(hours=8)), tmpdir() / "automas"
    shutil.copytree(FX58, root); history = root / "history"; recs = collector.scan(history, set()); by = {r.run_id: r for r in recs}
    maa, first, okww, end = (by[f"2026-10-28/{u}/{s}"] for u, s in (("arknights", "MAA-05-01-00"), ("wuwa", "OK-WW-05-18-01"), ("wuwa", "OK-WW-05-19-51"), ("endfield", "MaaEnd-05-33-08")))
    ent = {"script": "MaaEnd", "run_id": end.run_id, "raw": dict(end.raw)}; got, ok_l = collector.resolve_history_log(history, ent), outcome.latest_okww_run_log(history)
    C, G = outcome.Check, makeup.GATHERING
    two = outcome.verdict([C("自动采集 真的走了路线", False, "30 秒就报", key=G), C("基质刷取 真的刷了", False, "5 秒就报", key="基质刷取"), C("MaaEnd 跑完", True)], "MaaEnd")
    st = outcome.verdict([C("自动采集的设置", False, "3 个路线选项", kind=outcome.SETTINGS)], "MaaEnd")
    w1 = "MaaEnd 这一轮有 1 项没干成，但它自己没报错：\n· 基质刷取 真的刷了：5 秒就报\n干成的：MaaEnd 跑完"
    stl = State(tmpdir() / "led"); stl.append_ledger(end); stl.mark_incomplete("2026-10-28", end.run_id, two)
    fw1 = '[2026-10-27 22:10:00.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute15End"}\n[2026-10-28 10:05:00.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute15Failed"}\n'
    fw2 = '[2026-10-27 23:58:00.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute15Start"}\n[2026-10-28 00:03:00.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute15End"}\n'
    check("history.db scan & B-01",
          ((len(recs), sorted(by), collector.scan(history, set(by))),
           (maa.ok, maa.started.astimezone(BJ).strftime("%H:%M"), maa.finished.astimezone(BJ).strftime("%H:%M"), maa.raw.get("sanity"), (maa.raw.get("drop_statistics") or {}).get("固源岩"), maa.raw.get("recruit_statistics"), maa.raw.get("automas_record_id"), maa.log_path.name),
           (first.transitional, first.failed_tasks, first.script, okww.ok, end.ok, end.finished.astimezone(BJ).strftime("%H:%M")),
           (got.parts[-3:], collector.resolve_history_log(history, {"run_id": "2026-10-28/x/y"}), cr._history_log(history, ent) == got,
            ok_l[0].parts[-2] in ("978d8567-f7bf-4f9f-b402-6afca1880ba0", "a1a4259e-e90d-4749-bbbd-57f63d6ffd62"),
            outcome.text(outcome.without(two, G)), stl.clear_incomplete_items("2026-10-28", end.run_id, G), outcome.text(stl.read_ledger("2026-10-28")[0].get("incomplete")),
            outcome.without(outcome.verdict([C("自动采集 真的走了路线", False, "x", key=G)], "MaaEnd"), G),
            outcome.without(st, G) == st,
            cr.judge(fw1, ["AutoCollectRoute15"], "2026-10-28 10:00:00"), cr.judge(fw2, ["AutoCollectRoute15"], "2026-10-27 23:57:00"))),
          ((4, sorted(["2026-10-28/arknights/MAA-05-01-00", "2026-10-28/wuwa/OK-WW-05-18-01", "2026-10-28/wuwa/OK-WW-05-19-51", "2026-10-28/endfield/MaaEnd-05-33-08"]), []),
           (True, "09:01", "09:17", 2, 24, {"4★": 2, "3★": 1}, "71bade62-8710-47f9-bd0d-3ef3f4efab47", "0.log"),
           (True, ["游戏更新成功，即将重启任务"], "OK-WW", True, True, "10:03"),
           (("2026-10-28", "b6acb2fc-cd77-4f28-86dd-6f192c7d2f86", "0.log"), None, True, True, w1, True, w1, None, True, {"AutoCollectRoute15": False}, {"AutoCollectRoute15": True})))

    with _cap(logging.getLogger(collector.log.name), _Lines) as cap:
        bad = tmpdir() / "bad" / "automas"; (bad / "data").mkdir(parents=True); (bad / "history").mkdir()
        (bad / "data" / "history.db").write_bytes(b"not a db" * 50); collector._db_fail_streak[0] = 0
        for _ in range(5): collector._db_rows(bad / "history")
        w5 = len([m for lv, m in cap.lines if lv == "WARNING" and "历史记录库读不了" in m])
        collector._db_rows(history); sr = collector._db_fail_streak[0]; (root / "data" / "history.db").unlink()
    twin = tmpdir() / "twin"; shutil.copytree(FX58, twin / "automas")
    con = sqlite3.connect(twin / "automas" / "data" / "history.db")
    row, cols = list(con.execute("SELECT * FROM records WHERE script_name='MAA'").fetchone()), [r[1] for r in con.execute("pragma table_info(records)")]
    row[cols.index("id")], row[cols.index("timestamp")], row[cols.index("log_path")] = "0badc0de-0000-0000-0000-000000000000", row[cols.index("timestamp")] + 0.2, "2026-10-28/0badc0de-0000-0000-0000-000000000000/0.log"
    con.execute(f"INSERT INTO records VALUES ({','.join('?' * len(row))})", row); con.commit(); con.close()
    th = twin / "automas" / "history"; shutil.copytree(th / "2026-10-28" / "71bade62-8710-47f9-bd0d-3ef3f4efab47", th / "2026-10-28" / "0badc0de-0000-0000-0000-000000000000")
    idst = sorted(r.run_id for r in collector.scan(th, set()) if r.script == "MAA")
    (th / "2026-10-28" / "0badc0de-0000-0000-0000-000000000000" / "0.log").unlink(); collector._db_log_missing.clear()
    check("B-07 corrupt/missing/twin/wait",
          (w5, sr, collector.scan(history, set()), idst, [r.run_id for r in collector.scan(th, {"2026-10-28/arknights/MAA-05-01-00"}) if r.script == "MAA"]),
          (1, 0, [], ["2026-10-28/arknights/MAA-05-01-00", "2026-10-28/arknights/MAA-05-01-00-0badc0de"], []))

    # Per-route collect_retry (09-11)
    FX = _fx("collect-retry-2026-09-11"); zh = json.loads((FX / "zh_cn.json").read_text(encoding="utf-8"))
    labels, NOW = cr.failed_labels_from_locale(zh), datetime(2026, 9, 12, 12, 0).astimezone()
    def rout(vd, bef=None):
        sd, snt = _failures(tmpdir(), bef), []
        with _swap(cr, latest_gathering_run=lambda e, h, l: ({"run_id": "r1"}, list(vd)), run_retry=lambda *a, **k: (dict(vd), ""), _locale=lambda d: zh):
            cr.maybe_run(_cr_eng(sd, sent=snt), now=NOW, day="2026-09-12")
        return [(t, a) for t, _, a in snt], sd
    gf, _ = rout({"AutoCollectRoute15": False}); gn, _ = rout({"AutoCollectRoute15": None})
    gr, _ = rout({"AutoCollectRoute15": False}, {"AutoCollectRoute15": ["2026-09-11"]}); gok, sdok = rout({"AutoCollectRoute15": True})
    rts = cr.failed_routes((FX / "automas-MaaEnd-06-17-17.log").read_text(encoding="utf-8"), labels)
    pts = cr.logged_override((FX / "mxu-app-override-line.log").read_text(encoding="utf-8")); ov = cr.build_override(pts, rts, "saturday")
    bad_d = False
    try: cr.build_override(pts, rts, "someday")
    except ValueError: bad_d = True
    mfw = '[2026-09-11 00:12:00.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute15End"}\n[2026-09-11 00:54:39.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute16Start"}\n[2026-09-11 00:57:10.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute16End"}\n[2026-09-11 00:58:00.000][INF] x [msg=Node.Action.Starting] {"name":"AutoCollectRoute15Failed"}\n'
    stf = tmpdir() / "failures.json"; d1, d2, d3 = cr.record_failures(stf, "2026-09-11", ["AutoCollectRoute15"]), cr.record_failures(stf, "2026-09-12", ["AutoCollectRoute15", "AutoCollectRoute16"]), cr.record_failures(stf, "2026-09-14", ["AutoCollectRoute16"])
    cr.clear_failures(stf, ["AutoCollectRoute15"])
    md0 = tmpdir() / "m0"; (md0 / "debug").mkdir(parents=True); pdef = cr.mxu_port(md0)
    _write(md0 / "debug" / "mxu-tauri.log", "[2026-09-12][01:27:08][INFO] Web server listening on http://127.0.0.1:12701\n[2026-09-12][01:27:16][INFO] Web server listening on http://127.0.0.1:12702 (fallback)\n")
    md = tmpdir() / "me"; _write(md / "debug" / "2026-09-12-1.log", "2026-09-12 00:00:00 INFO [App] nothing\n"); lnc = []
    vrf, nrf = cr.run_retry(md, ["AutoCollectRoute15"], "saturday", spawn=lambda e, c, a: lnc.append(e))
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(b'{"instances":{"automas":{"connected":true}}}')
        def do_POST(self): self.send_response(200); self.end_headers(); self.wfile.write(json.dumps({"echo": json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")}).encode())
        def log_message(self, *a): pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        with _swap(cr, MXU=f"http://127.0.0.1:{srv.server_port}/api"): api_r = (cr.api("/maa/state")["instances"]["automas"]["connected"], cr.api("/x", {"a": 1})["echo"])
    finally: srv.shutdown(); srv.server_close()

    hist = tmpdir() / "hist"; _write(hist / "d" / "b.log", (FX / "automas-MaaEnd-06-17-17.log").read_text(encoding="utf-8"))
    _write(hist / "d" / "c.log", "[2026-09-11 10:46:27.001] 任务开始: 🧺自动采集\n[2026-09-11 10:46:59.263] 线路1：受蚀玉化叶\n")
    _write(hist / "d" / "e.log", "[x] 任务开始: 🧺自动采集\n[y] 任务完成: 🧺自动采集\n")
    led = [{"script": "MAA", "run_id": "d/a"}, {"script": "MaaEnd", "run_id": "d/b"}, {"script": "MaaEnd", "run_id": "d/c"}]
    rb, rtsb = cr.latest_gathering_run(led, hist, labels); re_, rtse = cr.latest_gathering_run(led + [{"script": "MaaEnd", "run_id": "d/e"}], hist, labels)
    with _cap(logging.getLogger(cr.log.name.rsplit(".", 1)[0]), _Lines, logging.DEBUG) as lc:
        sdl = tmpdir(); engl = _cr_eng(sdl, maaend=sdl / "me"); cr._LOCALE_SAID.clear()
        with _swap(cr, latest_gathering_run=lambda e, h, l: ({"run_id": "r1"}, ["AutoCollectRoute15"] if l else [])):
            rno = [cr.maybe_run(engl, now=NOW, day="2026-09-12") for _ in range(2)]
            wno = (any("全部路线走通" in m for _, m in lc.lines), len([m for lv, m in lc.lines if lv == "WARNING" and "路线" in m]))
            _write(sdl / "me" / "locales" / "interface" / "zh_cn.json", "{ broken"); cr._LOCALE_SAID.clear(); lc.lines.clear(); cr.maybe_run(engl, now=NOW, day="2026-09-12")
            wbd = (any("读取语言对照文件失败" in m for lv, m in lc.lines if lv == "WARNING"), any("路线失败文案" in m for lv, m in lc.lines if lv == "WARNING"))
        stb = _write(tmpdir() / "collect-retry" / "failures.json", '{"AutoCollectRoute15": ["2026-09-11"'); lc.lines.clear()
        dbf = cr.record_failures(stb, "2026-09-12", ["AutoCollectRoute15"]); aside = [p.read_text(encoding="utf-8") for p in stb.parent.iterdir() if p.name != "failures.json"]
        wbf = len([m for lv, m in lc.lines if lv == "WARNING" and "failures" in m])
    es = [json.loads(x) for x in _fx("ledger-1008-maaend-two-lists.jsonl").read_text(encoding="utf-8").splitlines()]
    check("collect_retry main / silent-failure / retried_notes",
          ((gf, gn, gr, gok, _route_of(_texts.COLLECT_RETRY_OK, alert=True), _report.retry_line(sdok, "2026-09-12"), _report._retry_tech_line(sdok, "2026-09-12").startswith("自动采集补跑：走通 ")),
           (len(labels), "路线15：红矛叶采集失败" in labels, rts, cr.failed_routes("[x] 路线1：受蚀玉化叶\n[y] 任务完成: 自动采集", labels),
            len(pts), ov.get("AutoCollectRoute15Start") == {"enabled": True} and "AutoCollectRoute15Dispatch" in ov, not any(k.startswith(("AutoCollectRoute1S", "AutoCollectRoute4")) for k in ov),
            ov["AutoCollectScheduleEnabled"]["attach"].get("saturday"), ov["AutoCollectScheduleEnabled"]["attach"].get("friday"), ov.get("EnterCameraModeLongPress"), cr.logged_override("nothing"),
            ov["__MapNavigatorObstacleDevice_InteractPost"]["on_error"][0], (ov["ArkRelayObstacleCombatWait"]["pre_delay"], ov["ArkRelayObstacleCombatWait"]["max_hit"], ov["ArkRelayObstacleCombatWait"]["next"][-1], ov["__MapNavigatorObstacleDevice_InteractPost"]["on_error"][-1]), bad_d),
           (cr.judge(mfw, ["AutoCollectRoute15", "AutoCollectRoute16"], "2026-09-11 00:50:00"), cr.judge(mfw, ["AutoCollectRoute3"], "2026-09-11 00:50:00"),
            d1, cr.recurrent(d1), cr.recurrent(d2), cr.recurrent(d3), "AutoCollectRoute15" not in json.loads(stf.read_text(encoding="utf-8")), pdef, cr.mxu_port(md0), "找不到上一趟采集的参数" in nrf, lnc, vrf, api_r),
           ((rb["run_id"], rtsb), cr.latest_gathering_run([{"script": "MAA", "run_id": "d/a"}], hist, labels), (re_["run_id"], rtse), cr.route_label("AutoCollectRoute15", zh), hasattr(cr, "narrow_master"), hasattr(cr, "restore_master")),
           (rno, wno, wbd, dbf, wbf, aside, core.retried_notes(es).get("2026-10-08/endfield/MaaEnd-05-29-15", ""))),
          (([(_texts.COLLECT_RETRY_FAILED, True)], [(_texts.COLLECT_RETRY_FAILED, True)], [(_texts.COLLECT_RECURRENT, True)], [(_texts.COLLECT_RETRY_OK, True)], "group", "", True),
           (25, True, ["AutoCollectRoute15", "AutoCollectRoute16"], [], 26, True, True, True, True, {"key": 82}, None, "ArkRelayObstacleCombatWait", (8000, 4, "__MapNavigatorObstacleDevice_NoHit", "__MapNavigatorObstacleDevice_NoHit"), True),
           ({"AutoCollectRoute15": False, "AutoCollectRoute16": True}, {"AutoCollectRoute3": None}, {"AutoCollectRoute15": ["2026-09-11"]}, [], ["AutoCollectRoute15"], ["AutoCollectRoute15"], True, 12701, 12702, True, [], {"AutoCollectRoute15": None}, (True, {"a": 1})),
           (("d/b", ["AutoCollectRoute15", "AutoCollectRoute16"]), (None, []), ("d/e", []), "路线15：红矛叶", False, False),
           ([False, False], (False, 1), (True, True), {"AutoCollectRoute15": ["2026-09-12"]}, 1, ['{"AutoCollectRoute15": ["2026-09-11"'], "自动采集　后来在 10:35（东京 11:35）开始的那趟重试里做成了")))


def _part_collect_blocked():
    """Blocked gathering routes (#29, #170, #191): obstacle shots, millisecond boundaries, OCR, and 2nd round."""
    TMP = tmpdir(); _env(TMP, ARK_LOG_FILE=str(TMP / "relay.log"))
    from ark_relay.core import desktop as _desk, ledger as ledger_rows, texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.core.notify import route_of
    from ark_relay.features import collect_retry as cr, collector_maaend as cm, efstart, handle as verdict, maaend_launch, modes as _modes, outcome, report

    FX, ZH = _fx("collect-blocked-1005-1012"), json.loads((_fx("collect-retry-2026-09-11") / "zh_cn.json").read_text(encoding="utf-8"))
    R10, R11, PIC, ONE = "路线10：重红柱状菌", "路线11：重黯石", "{}___MapNavigatorObstacleDevice_InteractPost.png", "{}_MapNavigatorObstacleDevice_InteractPost.png"
    P1005, P1008A, P1008, P1012A, P1012 = (PIC.format(t) for t in ("2026.10.05-11.17.28.000", "2026.10.08-10.17.01.129", "2026.10.08-10.59.41.495", "2026.10.12-10.44.55.895", "2026.10.12-11.25.16.239"))
    P1008_1, P1012_1, P1012A_1 = (ONE.format(t) for t in ("2026.10.08-10.59.41.495", "2026.10.12-11.25.16.239", "2026.10.12-10.44.55.895"))
    log = lambda nm: (FX / nm).read_text(encoding="utf-8")
    def mdir(*pics):
        d = tmpdir(); (d / "debug" / "on_error").mkdir(parents=True); _write(d / "locales" / "interface" / "zh_cn.json", json.dumps(ZH, ensure_ascii=False))
        for p in pics: (d / "debug" / "on_error" / p).write_bytes(b"")
        return d

    raw = cm.parse_maaend_log(_write(tmpdir() / "39.log", log("MaaEnd-06-39-48.log")), mdir(P1005))
    blk = "\n".join(ledger_rows._block({"script": "MaaEnd", "ok": True, "raw": raw}, datetime(2026, 10, 5, 11, 30, 13)))
    ln = next(x for x in blk.split("；") + blk.splitlines() if "自动采集" in x and "走通" in x)
    cut, ltr, r4 = log("MaaEnd-06-47-30.log"), PIC.format("2026.09.11-12.30.00.000"), PIC.format("2026.09.11-10.53.40.000")
    rcut = cm.parse_maaend_log(_write(tmpdir() / "c.log", cut), mdir(ltr))
    cok = outcome.maaend_checks(log("MaaEnd-06-04-00.log") + "\n2026-10-12 10:57:01 INFO  [App] 自动执行任务完成，关闭自身\n", [P1012A], own_log=True)
    retc = [c for c in cok if c.kind == outcome.RETRY]
    check("blocked_routes / parse / cut-short / checks",
          ([cm.blocked_routes(log(nm), ps) for nm, ps in (("MaaEnd-06-39-48.log", [P1005]), ("MaaEnd-06-34-21.log", [P1008A, P1008]), ("MaaEnd-06-04-00.log", [P1012A, P1012]), ("MaaEnd-06-58-38.log", [P1012A, P1012]))],
           (raw.get("maaend_collect_blocked"), raw.get("maaend_collect_done"), raw.get("maaend_collect_total"), "自动采集 16/17 条走通" in blk, "战斗中无法使用" not in blk and "没采到" not in blk, texts.plain(ln)),
           (cm.blocked_routes(cut, [ltr, P1005, P1008, P1012A, P1012]), cm.route_windows(cut)[-1][1:], cm.blocked_routes(cut, [r4]), rcut.get("maaend_collect_blocked"), rcut.get("maaend_collect_done"), rcut.get("maaend_collect_total")),
           ([c.label for c in retc], [c.label for c in cok if not c.ok], [c.label for c in cok if "已重试恢复" in c.label], texts.plain(retc[0].label))),
          ([{R10: [w]} for w in (P1005, P1008, P1012A, P1012)], ([R10], 16, 17, True, True, []),
           ({}, (datetime(2026, 9, 11, 10, 55, 6, 912000), datetime(2026, 9, 11, 10, 55, 6, 912000)), {"路线4：纯晶多齿叶": [r4]}, None, 5, 5), ([texts.collect_blocked_check(R10)], [], [], [])))

    def mrun(vd, bef=None, day="2026-10-08", pics=(P1008A, P1008), rr=None):
        sd, hst, md = _failures(tmpdir(), bef), tmpdir(), mdir(*pics)
        _write(hst / "2026-10-08" / "endfield" / "MaaEnd-06-34-21.log", log("MaaEnd-06-34-21.log"))
        snt, ask = [], []
        with _swap(cr, _locale=lambda d: ZH, run_retry=rr or (lambda md, rs, *a, **k: (ask.append(list(rs)) or {r: vd for r in rs}, ""))):
            cr.maybe_run(_cr_eng(sd, maaend=md, hist=hst, sent=snt, ledger=[{"script": "MaaEnd", "run_id": "2026-10-08/endfield/MaaEnd-06-34-21"}]), now=datetime(2026, 10, 8, 12, 0, tzinfo=SERVER_TZ), day=day)
        sf = sd / "collect-retry" / f"{day}.json"
        return ask, snt, (json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}), (sd, md)

    ask, snt, _, (sd, md) = mrun(True); _, sf, _, _ = mrun(False); _, sr, _, _ = mrun(False, {"AutoCollectRoute10": ["2026-10-07"]})
    with _cap(cr.log) as w_nl:
        gnl = [cr.blocked_route_ids(log("MaaEnd-06-34-21.log"), [P1008], {k: v for k, v in ZH.items() if k != "option.AutoCollectRoute10.label"}) for _ in range(2)]
        wnl = sum("路线名里找不到" in m for m in w_nl.lines)
    fw = log("maafw-2026-10-12-routes9-11.log"); fw10 = "\n".join(x for x in fw.splitlines() if "AutoCollectRoute11" not in x)
    ms = {k: PIC.format("2026.10.12-10.45.39." + k) for k in ("400", "500", "600")}
    TE = '[2026-10-12 10:56:34.150][INF][Px2472][Tx52502][Utils/EventDispatcher.hpp][L65][MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg=Tasker.Task.Succeeded] [details={"entry":"AutoCollectSchedule","hash":"","task_id":200000001,"uuid":""}]'
    fwe, tp, ap = fw + "\n" + TE + "\n", PIC.format("2026.10.12-10.50.00.000"), PIC.format("2026.10.12-10.56.34.200")
    h11 = log("MaaEnd-06-04-00.log").split("[2026-10-12 10:47:16.806] 路线12")[0] + "[2026-10-12 10:56:34.179] 任务完成: 🧺自动采集\n"
    hp = _write(tmpdir() / "58.log", log("MaaEnd-06-58-38.log"))
    def e2e(pic, mt):
        md_ = mdir(pic); os.utime(md_ / "debug" / "on_error" / pic, (mt.timestamp(),) * 2)
        rc = RunRecord("2026-10-12/endfield/MaaEnd-06-58-38", "MaaEnd", "endfield", datetime(2026, 10, 12, 11, 9, 47, tzinfo=SERVER_TZ), datetime(2026, 10, 12, 11, 36, 56, tzinfo=SERVER_TZ), True, [], {}, log_path=hp)
        g_, rj = [], verdict._judged
        with _swap(verdict, _judged=lambda r, cs, w, **ex: (g_.extend(cs), rj(r, cs, w, **ex))[1]):
            verdict._verify_outcome(types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=str(md_), state_dir=tmpdir())), rc)
        return [c.label for c in g_ if c.kind == outcome.RETRY]
    md1 = mdir(P1012_1, "2026.10.12-11.20.00.000_AutoCollectRoute1Start.png"); raw1 = cm.parse_maaend_log(hp, md1); ci = outcome.maaend_checks(log("MaaEnd-06-04-00.log"), [P1012A])
    check("maybe_run / ms boundaries / single-underscore / incomplete",
          ((ask, [(t, route_of(t, alert=a)) for t, _, a in snt], report.retry_line(sd, "2026-10-08", md), report._retry_tech_line(sd, "2026-10-08", md),
            texts.plain(report._retry_tech_line(sd, "2026-10-08", md)), [(t, a) for t, _, a in sf], [(t, a) for t, _, a in sr], gnl, wnl),
           (cr.judge(fw, ["AutoCollectRoute10"], "2026-10-12 10:40:00"), cr.retry_blocked(fw, ["AutoCollectRoute10"], "2026-10-12 10:40:00", [P1012A, P1012]),
            cr.retry_blocked(fw, ["AutoCollectRoute10"], "2026-10-12 10:46:00", [P1012A]),
            [cm.in_window(datetime(2026, 1, 1, 0, 0, s), datetime(2026, 1, 1, 0, 0, 1), datetime(2026, 1, 1, 0, 0, 2)) for s in (0, 1, 2)],
            [cm.shot_time(n) for n in (PIC.format("2026.10.15-16.39.29.93"), P1012A, "2026.10.08-10.01.43.463_AutoCollectRoute1Start.png")],
            [(cm.blocked_routes(log("MaaEnd-06-04-00.log"), [ms[k]]), cr.retry_blocked(fw, ["AutoCollectRoute10", "AutoCollectRoute11"], "2026-10-12 10:40:00", [ms[k]])) for k in ("400", "500", "600")],
            cr.retry_blocked(fw10, ["AutoCollectRoute10"], "2026-10-12 10:40:00", [ms["400"], ms["500"]]),
            cm.blocked_routes(log("MaaEnd-06-58-38.log"), [PIC.format("2026.10.12-11.36.55.900")]), cm.blocked_routes(log("MaaEnd-06-58-38.log"), [PIC.format("2026.10.12-11.36.55.990")]),
            cr.ENTRY in cr._TASK_END.pattern, cm.blocked_routes(h11, [tp]), cr.retry_blocked(fwe, ["AutoCollectRoute10", "AutoCollectRoute11"], "2026-10-12 10:40:00", [tp]),
            cm.blocked_routes(h11, [ap]), cr.retry_blocked(fwe, ["AutoCollectRoute10", "AutoCollectRoute11"], "2026-10-12 10:40:00", [ap]),
            cr.retry_blocked(fw10 + "\n" + TE + "\n", ["AutoCollectRoute10"], "2026-10-12 10:40:00", [ms["400"], ms["500"]])),
           (e2e(P1012, datetime(2026, 10, 14, 9, 0, tzinfo=SERVER_TZ)), e2e(PIC.format("2026.10.11-11.25.16.239"), datetime(2026, 10, 12, 11, 25, 16, tzinfo=SERVER_TZ)),
            [cm.is_obstacle_shot(x) for x in (P1012_1, P1012, "2026.10.08-10.01.43.463_AutoCollectRoute1Start.png")], cm.obstacle_shots(md1),
            (raw1.get("maaend_collect_blocked"), raw1.get("maaend_collect_done"), raw1.get("maaend_collect_total")), cr._blocked_in(hp, md1, ZH),
            cr.retry_blocked(fw, ["AutoCollectRoute10"], "2026-10-12 10:40:00", [P1012A_1]),
            [c.label for c in outcome.maaend_checks(log("MaaEnd-06-58-38.log"), [P1012_1]) if c.kind == outcome.RETRY], mrun(True, pics=(P1008A, P1008_1))[0],
            [c.ok for c in ci if c.label == "MaaEnd 跑完"], [(c.ok, P1012A in c.detail) for c in ci if c.label == "界面没卡住"], [c.label for c in ci if c.kind == outcome.RETRY])),
          (([["AutoCollectRoute10"]], [(texts.COLLECT_RETRY_OK, "group")], "", "自动采集补跑：第一趟撞上「战斗中无法使用」没采到：路线10：重红柱状菌；走通 路线10：重红柱状菌", [],
            [(texts.COLLECT_RETRY_FAILED, True)], [(texts.COLLECT_RECURRENT, True)], [{}, {}], 1),
           ({"AutoCollectRoute10": True}, {"AutoCollectRoute10": [P1012A]}, {}, [False, True, False],
            [datetime(2026, 10, 15, 16, 39, 29, 93000), datetime(2026, 10, 12, 10, 44, 55, 895000), datetime(2026, 10, 8, 10, 1, 43, 463000)],
            [({R10: [ms["400"]]}, {"AutoCollectRoute10": [ms["400"]]}), ({R10: [ms["500"]]}, {"AutoCollectRoute10": [ms["500"]]}), ({R11: [ms["600"]]}, {"AutoCollectRoute11": [ms["600"]]})],
            {"AutoCollectRoute10": [ms["400"]]}, {"路线17：塔罗斯菌": [PIC.format("2026.10.12-11.36.55.900")]}, {}, True, {R11: [tp]}, {"AutoCollectRoute11": [tp]}, {}, {}, {"AutoCollectRoute10": [ms["400"], ms["500"]]}),
           ([texts.collect_blocked_check(R10)], [], [True, True, False], [P1012_1], ([R10], 16, 17), {"AutoCollectRoute10": [P1012_1]}, {"AutoCollectRoute10": [P1012A_1]},
            [texts.collect_blocked_check(R10)], [["AutoCollectRoute10"]], [False], [(False, True)], [texts.collect_blocked_check(R10)])))

    # #191 OCR + #170 2nd round + retry_ahead
    LOOT, CMB, mdo = "背包空间已满，已丢弃部分物品在场景内 | 协议纹石 | 灼壳虫", "戲斗中无法使用，请离战斗后尝沣", mdir(P1012, P1012A)
    cm._COMBAT_SHOT_CACHE.clear()
    try:
        with _swap(_desk, ocr_image_file=lambda _p: LOOT):
            lc = outcome.maaend_checks(log("MaaEnd-06-58-38.log") + "\n2026-10-12 11:32:00 自动执行任务完成\n", [P1012], maaend_dir=mdo)
            rl = cm.parse_maaend_log(hp, mdo)
    finally: cm._COMBAT_SHOT_CACHE.clear()
    A, B = "AutoCollectRoute10", "AutoCollectRoute11"
    fwl = lambda ts, msg, nm=None: f'[{ts}][INF][Px1][Tx1][Utils/EventDispatcher.hpp][L65][MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg={msg}] [details={{"name":"{nm}"}}]' if nm else f'[{ts}][INF][Px1][Tx1][Utils/EventDispatcher.hpp][L65][MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg={msg}] [details={{"entry":"AutoCollectSchedule","hash":"","task_id":1,"uuid":""}}]'
    wlk = lambda hm, rid, end="End": [fwl(f"{hm}:05.000", "Node.Recognition.Succeeded", rid + "Start"), fwl(f"{hm}:55.000", "Node.Action.Starting", rid + end)]
    S1, S2 = "2026-11-12 11:40:00", "2026-11-12 11:45:20"
    r1 = "\n".join(wlk("2026-11-12 11:41", B) + wlk("2026-11-12 11:43", A) + [fwl("2026-11-12 11:45:10.000", "Tasker.Task.Succeeded")])
    h1, h2, e2 = ONE.format("2026.11.12-11.43.30.000"), ONE.format("2026.11.12-11.46.30.000"), fwl("2026-11-12 11:48:10.000", "Tasker.Task.Succeeded")
    w2, f2 = r1 + "\n" + "\n".join(wlk("2026-11-12 11:46", A) + [e2]), r1 + "\n" + "\n".join(wlk("2026-11-12 11:46", A, end="Failed") + [e2])
    def two_r(stxt, ag, shs, sfail=False):
        sov, fwn, ags = [], {"t": ""}, {"n": 0}
        def api(p, b=None, timeout=30):
            if p.endswith("/agent/stop"): ags["n"] = 0; return {}
            if p.endswith("/tasks/start"):
                if sfail and sov: raise OSError("reset")
                if ags["n"]: raise urllib.error.HTTPError(p, 500, "agent", {}, None)
                ags["n"] = 2; sov.append(json.loads(b["tasks"][0]["pipeline_override"])); fwn["t"] = r1 if len(sov) == 1 else stxt; return {}
            return [{"handle": 1}] if "/maa/windows" in p else {"instances": {"automas": {"connected": True, "resource_loaded": True, "is_running": False}}}
        stmps, sn = [S1, S2, "2026-11-12 11:49:00"], {}
        clk = types.SimpleNamespace(sleep=lambda s: None, strftime=lambda f: stmps.pop(0) if stmps else "2026-11-12 11:59:00")
        with _swap(cr, api=api, _wait=lambda p, s, step=3.0: p(), _running=lambda n: {"MaaEnd.exe"}, mxu_port=lambda d, default=12701: 12701, time=clk, _close_game=lambda *a: "", _maafw_text=lambda d: fwn["t"]), \
             _swap(efstart, run_on_desktop=lambda *a, **k: types.SimpleNamespace(code=efstart.OK, reason="")), \
             _swap(maaend_launch, restore_override=lambda d: ({"CloseGamePC": {}}, "")), _swap(cm, obstacle_shots=lambda d: list(shs)):
            gv, nt = cr._bring_up_and_run(tmpdir(), [B, A], {"first": True}, spawn=lambda *a: None, timeout=1200, evidence=sn, state_dir=tmpdir(), again=ag)
        return gv, nt, sn, sov
    v1, n1, s1, o1 = two_r(w2, lambda rs: {"only": rs}, [h1]); v2, _, s2, _ = two_r(w2, lambda rs: {"only": rs}, [h1, h2])
    v3, _, s3, o3 = two_r(w2, lambda rs: {"only": rs}, [h1], True); v4, _, s4, o4 = two_r(w2, None, [h1]); v5, _, s5, o5 = two_r(w2, lambda rs: {"only": rs}, [])
    sda, ha, mda = tmpdir(), tmpdir(), mdir(P1008A, P1008); _write(ha / "2026-10-08" / "endfield" / "MaaEnd-06-34-21.log", log("MaaEnd-06-34-21.log"))
    ra = types.SimpleNamespace(run_id="2026-10-08/endfield/MaaEnd-06-34-21", script="MaaEnd", raw={}, started=datetime(2026, 10, 8, 10, 34, 21, tzinfo=SERVER_TZ))
    day_rows = [{"run_id": ra.run_id, "script": "MaaEnd"}]
    ea = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=sda, maaend_dir=str(mda), history_dir=str(ha), automas_dir=None),
                               state=types.SimpleNamespace(read_ledger=lambda d: list(day_rows)))
    with _swap(cr, _locale=lambda d: ZH), _swap(_modes, debug_active=lambda s, now=None: False):
        ra1 = cr.retry_ahead(ea, ra)
        # 今天早一遍已经走通 A（walked_today 读当天账本）：预告和真补一样，不再说要补它。
        with _swap(cr, walked_today=lambda ents, *a, **k: {A} if len(ents) > 1 else set()):
            day_rows.insert(0, {"run_id": "2026-10-08/endfield/MaaEnd-05-00-00", "script": "MaaEnd"}); ra_walked = cr.retry_ahead(ea, ra); day_rows.pop(0)
        _modes.debug_active = lambda s, now=None: True; ra2 = cr.retry_ahead(ea, ra)[1]
        _modes.debug_active = lambda s, now=None: False; _write(sda / "collect-retry" / "2026-10-08.json", '{"started":"x"}'); ra3 = cr.retry_ahead(ea, ra)[1]
        _write(sda / "collect-retry" / "2026-10-08.json", '{"started":"x","finished":"y"}'); ra4 = cr.retry_ahead(ea, ra)[1]
        ra5 = (cr.retry_ahead(ea, types.SimpleNamespace(run_id="x", script="MAA", raw={}, started=ra.started)), cr.retry_ahead(ea, types.SimpleNamespace(run_id="2026-10-08/endfield/MaaEnd-09-09-09", script="MaaEnd", raw={}, started=ra.started)))
    frr = lambda ok: (lambda md, rs, *a, **k: (k["evidence"].__setitem__("second_round", list(rs)), None if ok else k["evidence"].__setitem__("blocked", {r: [h2] for r in rs}), ({r: ok for r in rs}, ""))[2])
    _, sf2, stf2, _ = mrun(None, rr=frr(False)); _, so2, _, _ = mrun(None, rr=frr(True))
    check("#191 OCR & #170 2nd round & retry_ahead",
          (([cm.has_combat_block_text(t) for t in ("战斗中无法使用请脱离战斗尝试 | 中继器", CMB, "战斗中天法使用请脱离战门后尝", LOOT, "探索 | 日常·表象研究", "")],
            [cm.blocked_routes(log("MaaEnd-06-58-38.log"), [P1012], maaend_dir=mdo, ocr_fn=f) for f in (lambda _p: LOOT, lambda _p: CMB, lambda _p: None)],
            [cr.final_verdict(fw, [A], "2026-10-12 10:40:00", [], "", [P1012A], maaend_dir=mdo, ocr_fn=f) for f in (lambda _p: LOOT, lambda _p: CMB)],
            [c for c in lc if c.kind == outcome.RETRY], [(c.label, c.ok) for c in lc if "出错截图" in c.label], (rl.get("maaend_collect_blocked"), rl.get("maaend_collect_done"), rl.get("maaend_collect_total"))),
           (cr.final_verdict(r1, [B, A], S1, [], "", [h1]), cr.final_verdict(w2, [B, A], S1, [A], S2, [h1]), cr.final_verdict(w2, [B, A], S1, [A], S2, [h1, h2]),
            cr.final_verdict(f2, [B, A], S1, [A], S2, [h1])[0], cr.final_verdict(r1, [B, A], S1, [A], S2, [h1]), cr.STAMP_STALE.total_seconds() >= (cr.ROUNDS * 20 + 12) * 60),
           ((o1, v1, "超时" in n1, s1.get("second_round"), "blocked" in s1), (v2, s2.get("blocked"), s2.get("second_round")), (v3, s3.get("blocked"), s3.get("second_round"), len(o3)), (v4, len(o4), s4.get("second_round")), (v5, len(o5), s5.get("second_round"))),
           (ra1, ra_walked, ra2, ra3, ra4, ra5, [(t, a) for t, _, a in sf2], texts.collect_second_round([R10]) in sf2[0][1] and "补跑时又" in sf2[0][1], texts.plain(sf2[0][1]), stf2.get("second_round"), [(t, route_of(t, alert=a)) for t, _, a in so2], texts.collect_second_round([R10]) in so2[0][1])),
          (([True, True, True, False, False, False], [{}, {R10: [P1012]}, {R10: [P1012]}], [({A: True}, {}), ({A: False}, {A: [P1012A]})], [], [("出错截图 1 张（已重试恢复）", True)], (None, 17, 17)),
           (({B: True, A: False}, {A: [h1]}), ({B: True, A: True}, {}), ({B: True, A: False}, {A: [h2]}), {B: True, A: False}, ({B: True, A: False}, {}), True),
           (([{"first": True}, {"only": [A]}], {B: True, A: True}, False, [A], False), ({B: True, A: False}, {A: [h2]}, [A]), ({B: True, A: False}, {A: [h1]}, None, 1), ({B: True, A: False}, 1, None), ({B: True, A: True}, 1, None)),
           (([cr.route_label(A, ZH)], cr.AHEAD), ([], ""), cr.AHEAD_DEBUG, cr.AHEAD, cr.AHEAD_SPENT, (([], ""), ([], "")), [(texts.COLLECT_RETRY_FAILED, True)], True, [], [A], [(texts.COLLECT_RETRY_OK, "group")], True)))


def _part_collect_retry_cutoff_and_robustness():
    """Cut-off gathering retries (A-23, #110, #111), winproc UNKNOWN/timeout guards, and unreadable logs."""
    from ark_relay.core import texts, winproc
    from ark_relay.features import collect_retry as cr, preupdate as pc, report

    FX = _fx("collect-retry-2026-09-11"); zh = json.loads((FX / "zh_cn.json").read_text(encoding="utf-8"))
    labels, NOW, killed, ran = cr.failed_labels_from_locale(zh), datetime(2026, 9, 12, 12, 0).astimezone(), [], []
    LATEST = lambda e, h, l: ({"run_id": "r1"}, ["AutoCollectRoute15"])
    st_at = lambda sd, st: (f := sd / "collect-retry" / "2026-09-12.json") and (_write(f, json.dumps(st)) if st is not None else f)
    def out_cut(st, stop=False):
        f = st_at(tmpdir(), st); del ran[:], killed[:]
        with _swap(cr, _kill=lambda n: killed.append(n), latest_gathering_run=LATEST, _locale=lambda d: zh,
                   run_retry=lambda *a, **k: (ran.append(1), ({"AutoCollectRoute15": None}, "中继正在停止，不等开游戏的助手了") if stop else ({"AutoCollectRoute15": True}, ""))[1]), \
             _swap(pc, going_down=lambda: bool(ran) and stop):
            cr.maybe_run(_cr_eng(f.parents[1]), now=NOW, day="2026-09-12")
        return bool(ran), json.loads(f.read_text(encoding="utf-8"))

    cut = {"run_id": "r1", "routes": ["AutoCollectRoute15"], "started": (NOW - timedelta(hours=2)).isoformat()}
    do, ao = out_cut(cut); ko = list(killed[:2]); ds, a_s = out_cut(None, True); dt, at_ = out_cut(dict(cut, cut_off="earlier"))
    gs = tmpdir(); _write(gs / "collect-retry" / "2026-09-12.json", json.dumps(at_, ensure_ascii=False)); tl = report._retry_tech_line(gs, "2026-09-12")
    sd = tmpdir(); f = st_at(sd, cut); del killed[:]
    eb = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=sd, maaend_dir=str(sd), history_dir=str(sd), automas_dir=None), state=types.SimpleNamespace(read_ledger=lambda d: []), _scripts_running=lambda: True)
    with _cap(cr.log) as w:
        with _swap(cr, _kill=lambda n: killed.append(n), latest_gathering_run=LATEST, _locale=lambda d: zh):
            r12 = (cr.maybe_run(eb, now=NOW, day="2026-09-12"), cr.maybe_run(eb, now=NOW + timedelta(minutes=1), day="2026-09-12"))
        out_cut(cut); out_cut(dict(cut, cut_off="earlier"))
    said = [m for m in w.lines if "没跑完" in m]
    md = tmpdir() / "me"; (md / "debug").mkdir(parents=True); (md / "debug" / "2026-09-12-1.log").write_bytes((FX / "mxu-app-override-line.log").read_bytes()); del killed[:]
    with _swap(cr, _kill=lambda n: killed.append(n), _running=lambda n: set(), _wait=lambda p, s, step=3.0: False, mxu_port=lambda d: 12701, time=types.SimpleNamespace(sleep=lambda s: None, strftime=lambda f: "00:00:00", time=lambda: 0)):
        _, nu = cr.run_retry(md, ["AutoCollectRoute15"], "saturday", spawn=lambda *a: None)
    k_nu = sorted(killed)
    cs, att = [], {"n": 2}
    def fapi(p, b=None, timeout=30):
        cs.append(p.rsplit("/", 2)[-2] + "/" + p.rsplit("/", 1)[-1])
        if p.endswith("/agent/stop"): att["n"] = 0
        elif p.endswith("/tasks/start"):
            if att["n"]: raise urllib.error.HTTPError(p, 500, "agent", {}, None)
            att["n"] = 2
        return {}
    with _swap(cr, api=fapi, _wait=lambda p, s, step=3.0: p()): wc = cr._close_game("automas", {"CloseGamePC": {}}, lambda: {"is_running": False}, tmpdir())
    check("cut-off / A-23 / #110 / #111",
          ((do, ko, "finished" in ao, out_cut(dict(cut, started=(NOW - timedelta(minutes=10)).isoformat()))[0], out_cut(dict(cut, finished=NOW.isoformat()))[0],
            ds, "finished" in a_s, "passed" in a_s, dt, "finished" in at_, report.retry_line(gs, "2026-09-12"), "还没有结果" not in tl and "补跑两次都没跑完" in tl and "没结论" in tl, out_cut(None)[0]),
           (r12, len([m for m in said if "再补一次" in m]) >= 2, any("今天不再补" in m for m in said), "finished" in json.loads(f.read_text(encoding="utf-8")), [texts.plain(m) for m in said], all(cr._clock(cut["started"]) in m for m in said), cr._clock("earlier")),
           (nu, k_nu, wc, cs[:2])),
          ((True, ["MaaEnd.exe", "Endfield.exe"], True, False, False, True, False, False, False, True, "", True, True),
           ((False, False), True, True, False, [[] for _ in said], True, "earlier"), ("MaaEnd 起来 60 秒了还不响应", ["Endfield.exe", "MaaEnd.exe"], "", ["agent/stop", "tasks/start"])))

    # Robustness: winproc UNKNOWN/timeout + unreadable logs
    with _cap(cr.log) as w2:
        with _swap(winproc, any_running=lambda n: (winproc.ProcState.ALIVE, {"MaaEnd.exe"} & set(n))): r_al = cr._running(("MaaEnd.exe", "Endfield.exe"))
        with _swap(winproc, any_running=lambda n: (winproc.ProcState.UNKNOWN, set())): r_un = cr._running(("MaaEnd.exe",)); w_un = (len(w2.lines), [texts.plain(m) for m in w2.lines])
        kn, kto = [], []
        def k1(nms, *, tree=False, timeout=10.0): kn.append(list(nms)[0]); kto.append(timeout); return (False, "等待超时") if len(kn) == 1 else (True, "")
        w2.lines.clear()
        with _swap(winproc, terminate_by_name=k1), _swap(cr, _bring_up_and_run=lambda *a, **k: ({"AutoCollectRoute15": True}, "")):
            vk, nk = cr.run_retry(md, ["AutoCollectRoute15"], "saturday", spawn=lambda *a: None)
        w_k = (len(w2.lines), [texts.plain(m) for m in w2.lines])
    ff = lambda real, path, exc: (lambda s, *a, **k: (_ for _ in ()).throw(exc) if s == path else real(s, *a, **k))
    mdl = tmpdir() / "ml"; dbg = mdl / "debug"; dbg.mkdir(parents=True)
    ol, nw, vn = dbg / "2026-09-12-1.log", _write(dbg / "2026-09-12-2.log", "x"), _write(dbg / "2026-09-12-3.log", "y")
    ol.write_bytes((FX / "mxu-app-override-line.log").read_bytes())
    for fp, t_ in ((ol, 1700000100), (nw, 1700000200), (vn, 1700000300)): os.utime(fp, (t_, t_))
    cov, spw = [], []
    with _swap(Path, read_text=ff(Path.read_text, nw, PermissionError(13, "l")), stat=ff(Path.stat, vn, FileNotFoundError(2, "g"))), \
         _swap(cr, _kill=lambda n: None, _bring_up_and_run=lambda _m, rs, ov, **k: (cov.append(ov) or {r: True for r in rs}, "")):
        vfb, nfb = cr.run_retry(mdl, ["AutoCollectRoute15"], "saturday", spawn=lambda *a: None)
    bl = _write(tmpdir() / "mu" / "debug" / "2026-09-12-1.log", "x")
    with _swap(Path, read_text=ff(Path.read_text, bl, OSError(5, "io"))): vun, nun = cr.run_retry(bl.parents[1], ["AutoCollectRoute15"], "saturday", spawn=lambda *a: spw.append(a))
    he = tmpdir() / "he"; _write(he / "d" / "good.log", (FX / "automas-MaaEnd-06-17-17.log").read_text(encoding="utf-8")); lh = _write(he / "d" / "locked.log", "[x] 任务完成: 🧺自动采集\n")
    with _swap(Path, read_text=ff(Path.read_text, lh, PermissionError(13, "l"))):
        rg, rtsg = cr.latest_gathering_run([{"script": "MaaEnd", "run_id": "d/good"}, {"script": "MaaEnd", "run_id": "d/locked"}], he, labels)
        rl2 = cr.latest_gathering_run([{"script": "MaaEnd", "run_id": "d/locked"}], he, labels)
    check("winproc & unreadable logs robustness",
          ((r_al, r_un, w_un, vk, nk, kn, all(t > 0 for t in kto), w_k),
           (vfb, nfb, len(cov), vun, "找不到上一趟采集的参数" in nun, spw, rg and rg["run_id"], rtsg, rl2)),
          (({"MaaEnd.exe"}, None, (1, [[]]), {"AutoCollectRoute15": True}, "", ["MaaEnd.exe", "Endfield.exe"], True, (1, [[]])),
           ({"AutoCollectRoute15": True}, "", 1, {"AutoCollectRoute15": None}, True, [], "d/good", ["AutoCollectRoute15", "AutoCollectRoute16"], (None, []))))


def _part_collect_watch():
    """collect_watch live maafw tailing, no master narrowing, #187/#209 agreement/logout + .log.gz, and kqueue thread."""
    from ark_relay.core import watch as _watch
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import collect_retry as _cr, maaend_watchdog as collect_watch, makeup as _mk

    with _cap(_watch.log) as drops:
        LINES = (_fx("collect-watch-2026-09-14") / "maafw-attempt3.log").read_text(encoding="utf-8").splitlines()
        FULL = (["Route4", "Route5", "Route6", "Route10", "Route13", "Route14"], ["Route1", "Route2", "Route3", "Route15", "Route16", "Route17"])
        def setup():
            r = tmpdir(); mf = _write(r / "data" / "abc" / "Default" / "ConfigFile" / "mxu-MaaEnd.json", json.dumps({"instances": [{"tasks": [{"taskName": "AutoCollect", "enabled": True, "optionValues": {
                "AutoCollectSchedule": {"type": "checkbox", "caseNames": ["AutoCollectScheduleMonday"]}, "AutoCollectValleyIVRareRoutes": {"type": "checkbox", "caseNames": list(FULL[0])},
                "AutoCollectWulingRareRoutes": {"type": "checkbox", "caseNames": list(FULL[1])}, "AutoCollectMode": {"type": "select", "caseName": "Always"}}}]}]}, ensure_ascii=False))
            me = r / "MaaEnd"; (me / "debug").mkdir(parents=True); _write(me / "locales" / "interface" / "zh_cn.json", json.dumps({"option.AutoCollectRoute10.label": "路线10：<b>晶簇</b>"}, ensure_ascii=False))
            sd = r / "state"; sd.mkdir(); cfg = types.SimpleNamespace(automas_dir=r, state_dir=sd, maaend_dir=me); n = _N()
            return cfg, mf, n, collect_watch.Watcher(cfg, n)
        lists = lambda f: (lambda ov: (ov["AutoCollectValleyIVRareRoutes"]["caseNames"], ov["AutoCollectWulingRareRoutes"]["caseNames"]))(json.loads(f.read_text(encoding="utf-8"))["instances"][0]["tasks"][0]["optionValues"])
        bf, fl = [ln for ln in LINES if "Route10Failed" not in ln and "Tasker.Task.Failed" not in ln], [ln for ln in LINES if "Route10Failed" in ln or "Tasker.Task.Failed" in ln]
        sl, r10 = next(ln for ln in LINES if "Tasker.Task.Starting" in ln), next(ln for ln in LINES if "Route10Failed" in ln)
        cfg, f, n, w = setup(); _, f2, _, w2 = setup(); w2.feed(r10); w2.feed(r10.replace("Route10", "Route15")); ftwo = list(w2.failed); w2.feed(sl)
        _, _, _, wa = setup(); ag = (_fx("maaend-2026-11-20") / "maafw-agreement-ocr.log").read_text(encoding="utf-8")
        for s in (ag, json.dumps({"text": "请您仔细阅读并同意以下协议"}), json.dumps({"text": "登录认证已失效"}),
                  '[2026-11-28 09:33:53.044][DBG][OCRer.cpp] [all_results_=[{"text":"Lv.60"}]] [filtered_results_=[]] [param_.expected=["自动登出","登录认证已失效","请您仔细阅读并同意以下协议"]]',
                  '[2026-11-28 09:33:54.000][DBG][PipelineParser.cpp] {"expected":["登录认证已失效","请您仔细阅读并同意以下协议"]}', "\n".join(LINES)):
            wa.feed(s)
        _, _, _, wgz = setup(); lgz, ht = wgz.log_path(), "[2026-11-20 09:34:00.000][INF] line1\n" * 5
        lgz.write_text(ht, encoding="utf-8"); wgz.poll(); (lgz.parent / "maafw.bak.2026.11.20-09.40.02.867.log.gz").write_bytes(gzip.compress((ht + ag).encode()))
        lgz.write_text("[2026-11-20 09:40:03.000][INF] fresh\n", encoding="utf-8"); wgz.poll()
        _, _, _, wold = setup(); lo = wold.log_path(); sgz = lo.parent / "maafw.bak.2026.11.19-09.40.02.867.log.gz"
        sgz.write_bytes(gzip.compress((ht * 20 + ag).encode())); os.utime(sgz, (1700000000,) * 2)
        lo.write_text(ht * 10, encoding="utf-8"); wold.poll(); lo.write_text("[2026-11-20 09:00:00.000][INF] clean\n", encoding="utf-8"); wold.poll()
        nt_ = datetime(2026, 11, 20, 10, 0, tzinfo=SERVER_TZ)
        _, _, ne, we = setup(); echo = [ln for ln in LINES if "Route10Failed" in ln]; we.feed("\n".join(echo))
        _, fp, _, wp = setup(); lp = wp.log_path(); lp.write_text("\n".join(bf) + "\n", encoding="utf-8"); p0, off0 = wp.poll(), wp._main.offset
        lp.open("a", encoding="utf-8").write(fl[0][:100]); wp.poll(); hf = list(wp.failed)
        lp.open("a", encoding="utf-8").write(fl[0][100:] + "\n"); wp.poll(); ff_ = list(wp.failed)
        lp.rename(lp.parent / "maafw.bak.2026.09.14-11.20.24.685.log"); lp.write_text(sl.replace("10:53:13", "11:21:43") + "\n", encoding="utf-8"); wp.poll()
        baks = []
        for tail in ("\n".join(fl) + "\n", [ln for ln in fl if "Route10Failed" in ln][-1]):
            _, fb, _, wb = setup(); lpb = wb.log_path(); lpb.write_text("\n".join(bf) + "\n", encoding="utf-8"); wb.poll()
            lpb.open("a", encoding="utf-8").write(tail); lpb.rename(lpb.parent / "maafw.bak.2026.09.14-11.20.24.685.log"); lpb.write_text("x\n", encoding="utf-8"); wb.poll(); baks.append((wb.failed, lists(fb)))
        cfgt, _, n_t, _ = setup(); lpt = Path(cfgt.maaend_dir) / "debug" / "maafw.log"; lpt.write_text("\n".join(bf) + "\n", encoding="utf-8")
        with _cap(collect_watch.cw_log, Lines, logging.INFO) as ic, _swap(collect_watch, COALESCE_SECONDS=0.05):
            st_ok = collect_watch.start(cfgt, n_t)
            lpt.open("a", encoding="utf-8").write("\n".join(fl) + "\n" + sl.replace("Tasker.Task.Starting", "Tasker.Task.Failed").replace("10:53:13", "11:21:43") + "\n")
            (lpt.parent / "mxu-agent-0-1.log").write_text("x", encoding="utf-8"); dl = time.monotonic() + 8
            while time.monotonic() < dl and not any("Route10" in m for m in ic.lines): time.sleep(0.02)
            det = any("Route10" in m for m in ic.lines); collect_watch.stop_all(timeout=2.0)
        check("collect_watch feed / #187 / poll / bak / live thread",
              ((w.feed("\n".join(bf)), w.feed("\n".join(fl)), lists(f), (Path(cfg.state_dir) / "collect-retry" / "narrow.json").exists(), w.failed, n.sent, hasattr(collect_watch.Watcher, "_narrow"), hasattr(_cr, "narrow_master")),
               (ftwo, lists(f2), w2.failed, w2.feed(sl)),
               ((wa.agreement_seen, wa.logout_seen, wa.failed), wgz.agreement_seen, wold.agreement_seen, "请您仔细阅读并同意以下协议" in _cr._maafw_text(lgz.parent),
                [_mk.eligible(RunRecord("r1", "MaaEnd", "u", nt_, nt_, False, ["赠送干员礼物"], raw=rw), nt_) for rw in ({"maaend_agreement_at": "09:34:28"}, {"maaend_logged_out_at": "09:34:28"}, {"maaend_agreement_at": "09:34:28", "maaend_logged_out_at": "10:30:00"})]),
               (len(echo) >= 2, we.failed, ne.sent, p0, hf, ff_, wp.failed, lists(fp), wp._main.offset == lp.stat().st_size, baks),
               (st_ok, det, collect_watch.start(types.SimpleNamespace(maaend_dir=None, state_dir=str(tmpdir())), _N()), drops.lines)),
              (([], [], FULL, False, ["Route10"], [], False, False), (["Route10", "Route15"], FULL, [], []),
               ((2, 1, ["Route10"]), 1, 0, True, [False, True, False]),
               (True, ["Route10"], [], [], [], ["Route10"], [], FULL, True, [(["Route10"], FULL)] * 2), (True, True, False, [])))


def _part_makeup_core():
    """Auto-makeup core: eligibility, stash_first/restore, 1/day, alarms, shutdown wait, MAA work_done, midnight, boot."""
    TMP = tmpdir(); AUTOMAS = TMP / "AUTO-MAS"; write_mas_yaml(AUTOMAS, scripts=[], queues=[]); (TMP / "history").mkdir(); _env(TMP, ARK_AUTOMAS_DIR=str(AUTOMAS))
    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file", "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")
    import boot_stages
    from ark_relay.core import engine as eng_mod, ledger as core, mastercfg, texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands, gameupdate, handle, makeup, masterhold, modes as _modes, report, shutdown, trigger
    from ark_relay.features.collector_maaend import BAG_FULL

    FX = _fx("maaend-2026-09-10"); MASTER = json.loads((FX / "master-before.json").read_text(encoding="utf-8"))
    MSTASH = copy.deepcopy(MASTER); tsks = MSTASH["instances"][0]["tasks"]
    tsks.insert(len(tsks) - 1, {"id": "stash01", "taskName": "StashBackpack", "enabled": False, "enabledByController": {"Win32-Front": False}})
    tsks.insert(len(tsks) - 1, {"id": "decomp1", "taskName": "DecomposeWeaponEssence", "enabled": True, "enabledByController": {"Win32-Front": True}})
    THREE, WHOLE, LOGIN = ["赠送干员礼物", "基质刷取", "日常奖励领取"], makeup.WHOLE_MAAEND, ["MAA 未能正确登录 PRTS"]
    NOW = datetime.now(tz=SERVER_TZ).replace(hour=12, minute=0, second=0, microsecond=0); day, earlier = f"{NOW:%Y-%m-%d}", NOW - timedelta(hours=1)
    mp = lambda r: r / "data" / "sid" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
    pm = lambda doc: ((r := tmpdir()), _write(mp(r), json.dumps(doc, ensure_ascii=False, indent=2)), r)[2]
    mof = lambda r: json.loads(mp(r).read_text(encoding="utf-8"))
    enab = lambda d: [t["taskName"] for t in d["instances"][0]["tasks"] if t.get("enabled") and not t["taskName"].startswith("__")]
    bld = lambda am=None: _engine(_Notes2(), automas_dir=am, maaend_dir=FX)
    rec = lambda sc, st, ok=False, fl=None, rw=None, rid=None: ((u := {"MAA": "arknights", "MaaEnd": "endfield", "OK-WW": "wuwa"}[sc]),
        RunRecord(rid or f"{st:%Y-%m-%d}/{u}/{sc}-{st:%H-%M-%S}", sc, u, st, st + timedelta(minutes=5), ok, list(fl or ([] if ok else ["x"])),
                  {**({"in_game": False} if fl == LOGIN else {}), **(rw or {})}))[1]   # 登录失败那一轮 MAA 日志里开始唤醒没走完
    hold = lambda e, r: (e.state.append_ledger(r), e._pending.__setitem__((r.script, r.user), r))
    alrm = lambda e: [t for t, _, a in e.notifier.sent if a]
    mkof = lambda e, sc, d=None: makeup.read_marker(e.cfg.state_dir, d or day).get(sc) or {}
    dls = lambda e: (report.makeup_line(e.cfg.state_dir, day), report._makeup_tech_line(e.cfg.state_dir, day))
    dispatched, killed = [], []; disp_ok = lambda sc: (dispatched.append(sc), (True, f"脚本「{sc}」已单独开跑"))[1]

    with _swap(handle, _ship_evidence=lambda e, r: "", _weekly_gates=lambda e, r: None), _swap(makeup, _kill_game=lambda: killed.append(makeup.GAME_EXE), _dispatch=disp_ok):
        # 1. Eligibility & no-narrow & stash_first & no-id tasks
        el_r = [makeup.eligible(rec(sc, st, rw=rw), NOW) for sc, st, rw in (("MaaEnd", earlier, None), ("MAA", earlier, None), ("OK-WW", earlier, None),
                ("MaaEnd", NOW - timedelta(days=1), None), ("MaaEnd", earlier, {"maintenance": "维护"}), ("MaaEnd", earlier, {"maaend_unreachable": True}),
                ("MaaEnd", earlier, {"maaend_unreachable_shape": True}), ("MAA", earlier, {"manual_stop": "10:00 停一切"}))]
        nn_ok = all(((rm := pm(doc)), (t0 := mp(rm).read_text(encoding="utf-8")), (e := bld(rm)), hold(e, rec("MaaEnd", earlier, fl=fl)), dispatched.clear(),
                     (makeup.maybe_run(e, NOW), list(dispatched), mp(rm).read_text(encoding="utf-8") == t0, enab(mof(rm)) == enab(doc), mkof(e, "MaaEnd").get("tasks")) == (True, ["MaaEnd"], True, True, [WHOLE]))[5]
                    for fl in (THREE, ["自动采集"], ["应急理智加强剂"], ["基质刷取"]) for doc in (MASTER, MSTASH))
        cfgn = types.SimpleNamespace(automas_dir=pm(MASTER), state_dir=tmpdir(), maaend_dir=FX)
        r2 = pm(MSTASH); c2 = types.SimpleNamespace(automas_dir=r2, state_dir=tmpdir(), maaend_dir=FX); sf1 = makeup.stash_first(c2, "r3", NOW); d2 = mof(r2)
        st_t = next(t for t in d2["instances"][0]["tasks"] if t["taskName"] == "StashBackpack"); sf2 = makeup.stash_first(c2, "r3b", NOW); masterhold.restore(c2)
        # 补跑占着母本时手机改终末地开关：先改回再写，事后补跑那一下改回不会把这次改的冲掉
        r4 = pm(MSTASH); c4 = types.SimpleNamespace(automas_dir=r4, state_dir=tmpdir(), maaend_dir=FX); makeup.stash_first(c4, "rp", NOW)
        sm4 = commands.apply_for_cfg(c4, {"action": "set_master", "confirmed": True, "game": "MaaEnd", "path": "DecomposeWeaponEssence/@enabled", "value": False})
        masterhold.restore(c4)
        check("phone edit while the make-up holds the master survives the make-up's restore",
              (sm4[0], masterhold.holder(c4.state_dir), next(t["enabled"] for t in mof(r4)["instances"][0]["tasks"] if t["taskName"] == "DecomposeWeaponEssence"),
               enab(mof(r4)) == [n for n in enab(MSTASH) if n != "DecomposeWeaponEssence"]), (True, "", False, True))
        eb = bld(pm(MSTASH)); hold(eb, rec("MaaEnd", earlier, fl=["基质刷取"], rw={"maaend_fail_causes": {"基质刷取": BAG_FULL}})); dispatched.clear()
        okb = makeup.maybe_run(eb, NOW); db = mof(eb.cfg.automas_dir); tksb = mkof(eb, "MaaEnd")["tasks"]; eb._verify_outcome = lambda x: None
        handle._handle(eb, rec("MaaEnd", NOW + timedelta(minutes=1), ok=True, rw={"tasks_done": ["基质刷取"], "tasks_evidence": {"基质刷取": "当前理智 234/360"}}))
        ens = bld(pm(MASTER)); hold(ens, rec("MaaEnd", earlier, fl=["基质刷取"], rw={"maaend_fail_causes": {"基质刷取": BAG_FULL}})); dispatched.clear(); okns = makeup.maybe_run(ens, NOW)
        m3 = copy.deepcopy(MASTER); t3 = m3["instances"][0]["tasks"]; t3.insert(3, {"taskName": "VisitFriends", "enabled": True})
        t3.insert(5, {"taskName": "SellProduct", "enabled": True, "enabledByController": {"Win32-Front": True}}); t3.append({"taskName": "StashBackpack", "enabled": False})
        r3 = pm(m3); c3 = types.SimpleNamespace(automas_dir=r3, state_dir=tmpdir(), maaend_dir=FX); sf3 = makeup.stash_first(c3, "rg", NOW); d3 = mof(r3)
        noid = [t for t in d3["instances"][0]["tasks"] if "id" not in t]; masterhold.restore(c3); lbls = makeup._labels(FX)
        check("eligible / no-narrow / stash_first / BAG_FULL / no-id",
              (el_r, (lbls.get("GiftOperator"), lbls.get("AutoEssence"), lbls.get("DailyRewards")), [n for n in ("plan_maaend", "narrow_master", "SKIP_TASKS", "NEVER_ENABLE") if hasattr(makeup, n)], nn_ok,
               (makeup.stash_first(cfgn, "r3", NOW), sf1, [t["taskName"] for t in d2["instances"][0]["tasks"] if not t["taskName"].startswith("__")][0], st_t["enabled"], st_t["enabledByController"], sf2, mof(r2) == MSTASH),
               (okb, [t["taskName"] for t in db["instances"][0]["tasks"] if not t["taskName"].startswith("__")][0], sorted(set(enab(db)) - {"StashBackpack"}) == sorted(enab(MSTASH)), tksb, mof(eb.cfg.automas_dir) == MSTASH, dls(eb), okns, mof(ens.cfg.automas_dir) == MASTER, mkof(ens, "MaaEnd")["note"]),
               (sf3, sorted((t["taskName"], t["enabled"]) for t in noid), [t.get("enabledByController") for t in noid if t["taskName"] == "SellProduct"],
                [t["taskName"] for t in d3["instances"][0]["tasks"] if not t["taskName"].startswith("__")][0], sorted(enab(d3)) == sorted(enab(m3) + ["StashBackpack"]), mof(r3) == m3)),
              ([True, True, False, False, False, False, True, False], ("赠送干员礼物", "基质刷取", "日常奖励领取"), [], True,
               ((False, "母本里没有存放背包这一项，没法先清背包"), (True, ""), "StashBackpack", True, {"Win32-Front": True}, (False, ""), True),
               (True, "StashBackpack", True, ["存放背包", WHOLE], True, ("", f"终末地失败后自动补跑「存放背包、{WHOLE}」，走通了（原来失败于：基质刷取）"), True, True, "背包满了，但母本里没有存放背包这一项，没法先清背包"),
               ((True, ""), [("SellProduct", True), ("StashBackpack", True), ("VisitFriends", True)], [{"Win32-Front": True}], "StashBackpack", True, True)))

        # 2. 1/day lifecycle, MAA failed flush, overnight, OK-WW, undone, routes
        dispatched.clear(); e = bld(pm(MASTER)); r = rec("MaaEnd", earlier, fl=THREE); hold(e, r); h0 = makeup.holding(e, r, NOW)
        makeup._dispatch = lambda sc: (dispatched.append(sc), (False, "连不上 AUTO-MAS"))[1]
        mr1 = makeup.maybe_run(e, NOW); mk1 = mkof(e, "MaaEnd"); h1 = makeup.holding(e, r, NOW)
        thr = (makeup.maybe_run(e, NOW + timedelta(seconds=30)), len(dispatched), makeup.next_moment(e.cfg.state_dir, NOW)[0])
        makeup._dispatch = disp_ok; t2 = NOW + timedelta(seconds=makeup.RETRY_GAP_S + 1); mr2 = makeup.maybe_run(e, t2); mk2 = mkof(e, "MaaEnd")
        infl = (makeup.holding(e, r, t2), makeup.in_flight(e.cfg.state_dir, t2), makeup.maybe_run(e, t2 + timedelta(seconds=5)), dispatched.count("MaaEnd"), hasattr(e, "_gu_rerun_at"))
        e._verify_outcome = lambda x: None
        handle._handle(e, rec("MaaEnd", t2 + timedelta(minutes=1), ok=True, rw={"tasks_done": THREE, "tasks_evidence": {"赠送干员礼物": "a", "基质刷取": "b", "日常奖励领取": "c"}}))
        bf_n = len(e.notifier.sent); e._flush_pending(); r0 = {x["run_id"]: x for x in e.state.read_ledger(day)}[r.run_id]; dtt, dtb = core.format_daily(day, e.state.read_ledger(day))

        em = bld(); hold(em, rec("MAA", earlier, fl=LOGIN)); em._flush_pending(); ps_, pp_ = list(em.notifier.sent), list(em._pending)
        dispatched.clear(); nk = len(killed); makeup.maybe_run(em); handle._handle(em, rec("MAA", datetime.now(tz=SERVER_TZ) + timedelta(seconds=1), fl=LOGIN)); em._flush_pending()
        ey = bld(); hold(ey, rec("MaaEnd", NOW - timedelta(days=1, hours=1), fl=THREE)); ey._flush_pending()
        ew = bld(); hold(ew, rec("OK-WW", earlier, fl=["OK-WW 运行超时"])); ew._flush_pending()
        sdcr = tmpdir(); _write(sdcr / "collect-retry" / f"{day}.json", json.dumps({"passed": [], "failed": ["AutoCollectRoute15"], "unknown": [], "recurrent": ["AutoCollectRoute15"]}))
        und = []
        for sc in ("MaaEnd", "OK-WW"):
            eu = bld(); x = rec(sc, earlier, ok=True); eu.state.append_ledger(x); eu._verify_outcome = lambda r: "有 1 项没干成"; handle._handle_success(eu, x, (x.script, x.user))
            und.append((alrm(eu), eu.state.read_ledger(f"{earlier:%Y-%m-%d}")[0].get("incomplete")))
        check("1/day lifecycle / MAA fail / overnight / undone",
              (((h0, mr1, mk1["result"], mk1["tries"], h1, thr), (mr2, mk2["result"], mk2["tries"], mk2["tasks"], killed[-1:], infl),
                (mkof(e, "MaaEnd")["result"], mof(e.cfg.automas_dir) == MASTER, bool((r0.get("raw") or {}).get("makeup_ok")), dict(e._pending), hasattr(e, "_recovered"), alrm(e), len(e.notifier.sent) == bf_n, makeup.in_flight(e.cfg.state_dir, t2 + timedelta(minutes=2)), dtt, "❌" not in dtb, dls(e))),
               (ps_, pp_, dispatched, mkof(em, "MAA")["tasks"], len(killed) == nk, mkof(em, "MAA")["result"], alrm(em), em.notifier.sent[-1][1].splitlines()[0], dict(em._pending), dls(em)),
               ((alrm(ey), "没补跑：没等到补跑就过了零点" in ey.notifier.sent[-1][1], dict(ey._pending)), len(alrm(ew)), route_of(texts.COLLECT_RETRY_FAILED, alert=True), route_of(texts.COLLECT_RECURRENT, alert=True),
                report.retry_line(sdcr, day), "连续两天没走通 AutoCollectRoute15" in report._retry_tech_line(sdcr, day), und)),
              (((True, True, makeup.COULDNT_RUN, 1, True, (True, 1, NOW + timedelta(seconds=makeup.RETRY_GAP_S))), (True, makeup.DISPATCHED, 2, [WHOLE], ["Endfield.exe"], (False, ["MaaEnd"], False, 2, False)),
                (makeup.OK, True, True, {}, False, [texts.makeup_passed("终末地", "早班")], True, [], f"📋 {day[5:]} · 今日日报", True, ("", f"终末地失败后自动补跑「{WHOLE}」，走通了（原来失败于：赠送干员礼物、基质刷取、日常奖励领取）"))),
               ([], [("MAA", "arknights")], ["MAA"], ["整个 MAA"], True, makeup.FAILED, [texts.unresolved("明日方舟", "早班")], "明日方舟早班没跑成，补跑也没成：卡在 MAA 未能正确登录 PRTS", {}, ("", "明日方舟失败后自动补跑，还是没成（明日方舟 未能正确登录 PRTS）")),
               (([texts.unresolved("终末地", "早班")], True, {}), 1, "group", "group", "", True, [([texts.unresolved_undone("终末地", "早班")], "有 1 项没干成"), ([texts.ROUND_INCOMPLETE], "有 1 项没干成")])))

        # 3. Shutdown wait, stale, busy, _prepare_maaend error, cache invalidation, debug mode, MAA work_done
        es = bld(); es.cfg.shutdown_after_run = True; es._handled_any = True; es._started_at = NOW - timedelta(hours=3); es.cfg.shutdown_min_uptime = 0
        es._report_cutoff = lambda n: n - timedelta(minutes=5); es._last_round_manual = lambda n, en: False; hold(es, rec("MAA", earlier, fl=LOGIN))
        with _swap(shutdown, _not_shift=lambda *a: None):
            v1 = shutdown.decide(es, NOW); shutdown._say_if_moment_passed(es, NOW, v1); dispatched.clear(); es._maybe_makeup(NOW); v2 = shutdown.decide(es, NOW)
            es._scripts_running = lambda: True; v3 = shutdown.decide(es, NOW); shutdown._say_if_moment_passed(es, NOW, v3); es._scripts_running = lambda: False
            es.state.append_ledger(rec("MAA", earlier - timedelta(minutes=1), ok=True, rid=f"{day}/arknights/MAA-ok")); report._maybe_daily_report(es, NOW)
            nms = makeup.next_moment(es.cfg.state_dir, NOW)[0]; st_ = NOW + timedelta(minutes=makeup.STALE_MIN + 1); makeup.maybe_run(es, st_)
        ebs = bld(); hold(ebs, rec("MAA", earlier, fl=["x"])); ebs._scripts_running = lambda: True; dispatched.clear(); rbs = (makeup.maybe_run(ebs, NOW), list(dispatched))
        ep = bld(pm(MASTER)); bp = rec("MaaEnd", earlier, fl=THREE); hold(ep, bp)
        with _swap(makeup, _prepare_maaend=lambda *a, **k: (_ for _ in ()).throw(ValueError("bad json"))): rp = makeup.maybe_run(ep, NOW)
        ep._flush_pending()
        ask, ans = [], {"v": False}
        try:
            with _swap(eng_mod.config, IS_WINDOWS=True), _swap(eng_mod, _automas_busy=lambda: (ask.append(1), ans["v"])[1], subprocess=types.SimpleNamespace(run=lambda *a, **k: types.SimpleNamespace(stdout=b""), SubprocessError=_real_sub.SubprocessError)):
                eng_mod._SCRIPTS_CACHE.update(at=-1e9, val=False); c1 = (eng_mod.Engine._scripts_running(), len(ask))
                ec = bld(); hold(ec, rec("MAA", earlier, fl=LOGIN)); ans["v"] = True; makeup.maybe_run(ec, NOW); c2_ = (eng_mod.Engine._scripts_running(), len(ask))
        finally: eng_mod._SCRIPTS_CACHE.update(at=-1e9, val=False)
        with _swap(_modes, debug_active=lambda *a, **k: True):
            ed = bld(); hd = rec("MAA", earlier, fl=LOGIN); hold(ed, hd); dispatched.clear(); makeup.maybe_run(ed, NOW)
            dbg_r = (list(dispatched), mkof(ed, "MAA").get("result"), "调试模式" in str(mkof(ed, "MAA").get("note")), handle.after_makeup(ed, hd)[0])
        wd_r = [bool(makeup.maa_work_done((em_ := bld()), (rm_ := rec("MAA", earlier, fl=fl, rw=rw)))) for fl, rw in ((LOGIN, None), (["模拟器启动失败"], {"in_game": False}), (["MAA 部分任务执行失败"], None), (LOGIN, {"sanity_spent": 72}), (LOGIN, {"drop_statistics": {"龙门币": 864}}), (LOGIN, {"medicine_used": 1}), ([""], None))]
        em1 = bld(); em1.state.append_ledger(rec("MAA", earlier - timedelta(minutes=30), fl=LOGIN, rw={"sanity_spent": 120, "medicine_used": 2}, rid=f"{day}/arknights/MAA-a1"))
        lm1 = rec("MAA", earlier, fl=LOGIN); hold(em1, lm1); mw1, mrm1 = makeup.maa_work_done(em1, lm1), makeup.maybe_run(em1, NOW); em1._flush_pending(); tlm1 = report._makeup_tech_line(em1.cfg.state_dir, day)
        em2 = bld(); em2.state.append_ledger(rec("MAA", earlier - timedelta(hours=3), ok=True, rw={"sanity_spent": 200}, rid=f"{day}/arknights/MAA-m")); lm2 = rec("MAA", earlier, fl=LOGIN); hold(em2, lm2); dispatched.clear(); makeup.maybe_run(em2, NOW)
        check("shutdown/busy/cache/debug/work_done",
              ((v1.code, v2.code, v3.code, [t for t, _, _ in es.notifier.sent if "关机" in t], es.state.report_sent(day), nms, mkof(es, "MAA")["result"], makeup.waiting(es, st_), dls(es)),
               (rbs, rp, mkof(ep, "MaaEnd")["result"], "ValueError" in mkof(ep, "MaaEnd")["note"], makeup.holding(ep, bp, NOW), alrm(ep), "补跑没能开跑（母本读写出错" in ep.notifier.sent[-1][1], report.makeup_line(ep.cfg.state_dir, day), report._makeup_tech_line(ep.cfg.state_dir, day).startswith("终末地失败后想自动补跑「赠送干员礼物")),
               (c1, c2_, dbg_r, wd_r),
               ("开始干活" in mw1, mrm1, mkof(em1, "MAA").get("result"), mkof(em1, "MAA").get("note", "").startswith("不补跑："), makeup.holding(em1, lm1, NOW), alrm(em1), "理智药" in em1.notifier.sent[-1][1], report.makeup_line(em1.cfg.state_dir, day), "失败后没有自动补跑（" in tlm1, [w for w in ("sanity", "medicine", "drop") if w in tlm1], makeup.maa_work_done(em2, lm2), list(dispatched))),
              (("makeup", "makeup", "makeup", [], False, NOW + timedelta(minutes=makeup.STALE_MIN, seconds=1), makeup.NO_RECORD, [], ("", f"明日方舟失败后派了自动补跑，{makeup.STALE_MIN} 分钟没跑出记录")),
               ((False, []), False, makeup.GAVE_UP, True, False, [texts.unresolved("终末地", "早班")], True, "", True),
               ((False, 1), (True, 2), ([], makeup.GAVE_UP, True, handle.UNRESOLVED), [False, False, True, True, True, True, True]),
               (True, False, makeup.GAVE_UP, True, False, [texts.unresolved("明日方舟", "早班")], True, "", True, [], "", ["MAA"])))

        # 4. Backup/restore guards, midnight, boot restore, run_script, booked, incomplete, corrupt marker
        rb = pm(MSTASH); t0 = mp(rb).read_text(encoding="utf-8"); cfgb = types.SimpleNamespace(automas_dir=rb, state_dir=tmpdir(), maaend_dir=FX)
        nf, bfp, wr, raw_ = cfgb.state_dir / "makeup" / "narrow.json", cfgb.state_dir / "makeup" / "master-backup.json", [], makeup.atomic_write_text
        with _swap(masterhold, atomic_write_text=lambda p, d: (wr.append(Path(p).name), raw_(p, d))[1]): makeup.stash_first(cfgb, "rb", NOW)
        beq = bfp.read_text(encoding="utf-8") == t0; nf.write_text("{坏", encoding="utf-8"); bok, berr = masterhold.restore(cfgb)
        b_res1 = (wr, beq, "完整备份" in bok, berr, mp(rb).read_text(encoding="utf-8") == t0, nf.exists(), bfp.exists())
        makeup.stash_first(cfgb, "rc", NOW); nf.write_text("{坏", encoding="utf-8"); bfp.write_text("坏", encoding="utf-8"); nts = _Notes2()
        b2, e2 = masterhold.restore(cfgb, None, nts); masterhold.restore(cfgb, None, nts); masterhold.restore(cfgb, None, _Notes2()); chm = mp(rb).read_text(encoding="utf-8"); rsf = makeup.stash_first(cfgb, "rd", NOW)
        er = bld(rb); er.cfg.state_dir = cfgb.state_dir; br = rec("MaaEnd", earlier, fl=THREE); hold(er, br); dispatched.clear(); mrr = makeup.maybe_run(er, NOW); mkr = mkof(er, "MaaEnd"); nf.unlink(); masterhold.restore(cfgb)
        r5 = pm(MSTASH); c5 = types.SimpleNamespace(automas_dir=r5, state_dir=tmpdir(), maaend_dir=FX); makeup.stash_first(c5, "re", NOW); mp(r5).write_text("{坏", encoding="utf-8"); b5, e5 = masterhold.restore(c5)
        mp(r5).write_text(json.dumps(MSTASH, ensure_ascii=False), encoding="utf-8")
        with _swap(Path, unlink=lambda s, *a, **k: (_ for _ in ()).throw(PermissionError(13, "busy"))): b5u, e5u = masterhold.restore(c5)
        e5m = bld(pm(MASTER)); r5m = rec("MaaEnd", earlier, fl=THREE); hold(e5m, r5m)
        with _swap(masterhold, restore=lambda c, owner=None, notifier=None: (_ for _ in ()).throw(OSError("文件被占用"))): mr5 = makeup.maybe_run(e5m, NOW)
        check("backup / double-corrupt / unlink / restore errors",
              (b_res1, (b2, "都读不出来" in e2, [(t, a) for t, _, a in nts.sent], route_of(texts.MAKEUP_RESTORE_FAILED, alert=True), str(nf) in nts.sent[0][1], rsf, mp(rb).read_text(encoding="utf-8") == chm, mrr, dispatched, mkr.get("result"), "没能改回" in mkr.get("note", ""), makeup.holding(er, br, NOW), makeup.waiting(er, NOW), alrm(er), masterhold.broken(cfgb.state_dir)),
               ((b5, "读写不成" in e5, (c5.state_dir / "makeup" / "narrow.json").exists()), (b5u, "PermissionError" in e5u), (mr5, mkof(e5m, "MaaEnd").get("result"), "文件被占用" in mkof(e5m, "MaaEnd").get("note", ""), makeup.waiting(e5m, NOW), makeup.holding(e5m, r5m, NOW), makeup.next_moment(e5m.cfg.state_dir, NOW)))),
              ((["master-backup.json", "narrow.json", "mxu-MaaEnd.json"], True, True, "", True, False, False),
               ("", True, [(texts.MAKEUP_RESTORE_FAILED, True)], "group", True, (False, "上次临时改过的终末地设置还没改回，等我们这边改回"), True, False, [], makeup.GAVE_UP, True, False, [], [], False),
               (("", True, True), ("", True), (False, makeup.GAVE_UP, True, [], False, None))))

        mid = NOW.replace(hour=0, minute=2); yd = mid - timedelta(minutes=7); yday = f"{yd:%Y-%m-%d}"
        r6 = pm(MSTASH); e6 = bld(r6); yr = rec("MaaEnd", yd - timedelta(hours=1), fl=THREE); e6.state.append_ledger(yr); makeup.stash_first(e6.cfg, yr.run_id, yd); w3 = enab(mof(r6))
        makeup._write_marker(e6.cfg.state_dir, yday, {"MaaEnd": {"dispatched_at": yd.isoformat(), "result": makeup.DISPATCHED, "tries": 1, "run_id": yr.run_id, "tasks": THREE}})
        inf0, nm0 = makeup.in_flight(e6.cfg.state_dir, mid), makeup.next_moment(e6.cfg.state_dir, mid)[0]; makeup.maybe_run(e6, mid); st_st = enab(mof(r6))
        e6._script_running = lambda n: n == "MaaEnd"; makeup.maybe_run(e6, mid + timedelta(minutes=9)); sr_, inf1 = bool(mkof(e6, "MaaEnd", yday).get("seen_running_at")), makeup.in_flight(e6.cfg.state_dir, mid + timedelta(minutes=15))
        rmid = rec("MaaEnd", mid + timedelta(minutes=1), ok=True); makeup.on_record(e6, rmid); makeup.after_outcome(e6, rmid, None)
        e6n = bld(); makeup._write_marker(e6n.cfg.state_dir, yday, {"MaaEnd": {"dispatched_at": yd.isoformat(), "result": makeup.DISPATCHED, "tries": 1}}); makeup.maybe_run(e6n, mid + timedelta(minutes=20))
        boot_r = []
        with _swap(gameupdate, spmed_check=lambda c: ""), _swap(eng_mod, _automas_snapshot=None), _swap(mastercfg, prune_maaend_orphans=lambda a, b: (0, ""), migrate_maaend_options=lambda a, b: (0, "")):
            for sn, ago in (({"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "运行"}}}}}}]}, 2),
                            ({"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "完成"}}}}}}]}, 2), (None, 2),
                            ({"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "运行"}}}}}}]}, 30)):
                r7 = pm(MSTASH); c7 = types.SimpleNamespace(automas_dir=r7, state_dir=tmpdir(), maaend_dir=FX); n7 = datetime.now(tz=SERVER_TZ); makeup.stash_first(c7, "rf", n7)
                makeup._write_marker(c7.state_dir, f"{n7 - timedelta(minutes=ago):%Y-%m-%d}", {"MaaEnd": {"dispatched_at": (n7 - timedelta(minutes=ago)).isoformat(), "result": makeup.DISPATCHED, "tries": 1}})
                eng_mod._automas_snapshot = lambda s=sn: s; boot_stages._stage_reenable_maaend(c7, _Notes2(), logging.getLogger("test_makeup.boot")); boot_r.append(mof(r7) == MSTASH)

        sd8, oev = tmpdir(), os.environ.get("ARK_STATE_DIR"); os.environ["ARK_STATE_DIR"] = str(sd8)
        try:
            with _swap(commands, _mas=lambda p, b=None, timeout=20: {"data": {"sid1": {"Info": {"Name": "MaaEnd"}}}} if p == "/api/scripts/get" else {"status": "success"}): ok8, _ = commands.run_script("MaaEnd")
        finally: os.environ["ARK_STATE_DIR"] = oev
        n8 = trigger._read_dispatches(sd8); at8 = datetime.fromisoformat(n8[0]["at"]); e8 = bld(); e8.cfg.state_dir = sd8; e8._round_is_manual = lambda g: True
        rows8 = [{"run_id": "m", "script": "MAA", "user": "arknights", "ok": True, "started": (at8 - timedelta(hours=4)).isoformat(), "finished": (at8 - timedelta(hours=3, minutes=45)).isoformat()},
                 {"run_id": "mk", "script": "MaaEnd", "user": "endfield", "ok": True, "started": (at8 + timedelta(minutes=3)).isoformat(), "finished": (at8 + timedelta(minutes=20)).isoformat()}]
        bk = lambda seq, sr=makeup.DISPATCHED: ((eb_ := bld()), makeup._write_marker(eb_.cfg.state_dir, day, {"MAA": {"dispatched_at": NOW.isoformat(), "result": sr, "tries": 1, "tasks": ["整个 MAA"]}}), [(makeup.on_record(eb_, x), mkof(eb_, "MAA").get("result"))[1] for x in seq])[2]
        a1, ef_, eo_ = rec("MAA", NOW + timedelta(minutes=1), fl=LOGIN), rec("MAA", NOW + timedelta(hours=5), fl=["MAA 部分任务执行失败"]), rec("MAA", NOW + timedelta(hours=5), ok=True)
        a2 = rec("MAA", a1.finished + timedelta(seconds=5), ok=True)
        ei = bld(pm(MASTER)); inc = rec("MaaEnd", earlier - timedelta(minutes=30), ok=True, rid=f"{day}/endfield/MaaEnd-inc"); ei.state.append_ledger(inc); ei.state.mark_incomplete(day, inc.run_id, "有 1 项没干成")
        makeup._write_marker(ei.cfg.state_dir, day, {"MaaEnd": {"dispatched_at": NOW.isoformat(), "result": makeup.DISPATCHED, "tries": 1, "tasks": [WHOLE]}})
        mkr1 = rec("MaaEnd", NOW + timedelta(minutes=1), ok=True); makeup.on_record(ei, mkr1); incb = {x["run_id"]: x for x in ei.state.read_ledger(day)}[inc.run_id].get("incomplete")
        makeup.after_outcome(ei, mkr1, "MaaEnd 这一轮有 1 项没干成，但它自己没报错：\n· 基质刷取 真的刷了：x"); incf = {x["run_id"]: x for x in ei.state.read_ledger(day)}[inc.run_id].get("incomplete")
        ei.state.mark_incomplete(day, inc.run_id, "有 1 项没干成"); makeup._write_marker(ei.cfg.state_dir, day, {"MaaEnd": {"dispatched_at": NOW.isoformat(), "result": makeup.DISPATCHED, "tries": 1, "tasks": [WHOLE]}})
        mkr2 = rec("MaaEnd", NOW + timedelta(minutes=2), ok=True, rid=f"{day}/endfield/MaaEnd-mk2"); makeup.on_record(ei, mkr2); makeup.after_outcome(ei, mkr2, None)
        with _cap(makeup.log) as wcm:
            ecm = bld(pm(MASTER)); rcm = rec("MaaEnd", earlier, fl=THREE); hold(ecm, rcm); dispatched.clear(); badm = _write(makeup._marker_file(ecm.cfg.state_dir, day), '{"MaaEnd": {"dispatched_at": "20')
            cm_r = (makeup.attempted(ecm.cfg.state_dir, day, "MaaEnd"), makeup.holding(ecm, rcm, NOW), [makeup.maybe_run(ecm, NOW + timedelta(seconds=s)) for s in (0, 150, 300)], list(dispatched), badm.read_text(encoding="utf-8"), len([ln for ln in wcm.lines if badm.name in ln]), makeup.attempted(ecm.cfg.state_dir, "2000-01-01", "MaaEnd"))
        check("midnight / boot / run_script / booked / incomplete / corrupt",
              ((inf0, nm0, st_st == w3 and "StashBackpack" in w3, sr_, inf1, mkof(e6, "MaaEnd", yday).get("result"), bool(({x["run_id"]: x for x in e6.state.read_ledger(yday)}[yr.run_id].get("raw") or {}).get("makeup_ok")), mkof(e6n, "MaaEnd", yday).get("result")),
               boot_r, (ok8, [d["what"] for d in n8], shutdown._last_round_manual(e8, at8 + timedelta(minutes=25), rows8), getattr(e8, "_gu_rerun_at", None), shutdown._last_round_manual(e8, at8 + timedelta(hours=4), rows8 + [{"run_id": "h", "script": "MaaEnd", "user": "endfield", "ok": True, "started": (at8 + timedelta(hours=3)).isoformat(), "finished": (at8 + timedelta(hours=3, minutes=20)).isoformat()}])),
               (bk([a1, a2]), bk([a2, ef_]), bk([a1, eo_]), bk([a1, a1]), bk([eo_], makeup.NO_RECORD)),
               (incb, incf, {x["run_id"]: x for x in ei.state.read_ledger(day)}[inc.run_id].get("incomplete")), cm_r),
              ((["MaaEnd"], yd + timedelta(minutes=makeup.STALE_MIN, seconds=1), True, True, ["MaaEnd"], makeup.OK, True, makeup.NO_RECORD),
               [False, True, True, True], (True, ["脚本 MaaEnd"], False, None, True),
               ([makeup.FAILED, makeup.OK], [makeup.OK, makeup.OK], [makeup.FAILED, makeup.FAILED], [makeup.FAILED, makeup.FAILED], [makeup.NO_RECORD]),
               ("有 1 项没干成", "有 1 项没干成", ""), (True, False, [False, False, False], [], '{"MaaEnd": {"dispatched_at": "20', 1, False)))

    # 5. Cross-midnight ledger (10-02/10-03)
    def meng(days=("2026-10-02", "2026-10-03")):
        d = tmpdir()
        for dy in days: shutil.copy(_fx(f"ledger-midnight-{dy}.jsonl"), d / f"ledger-{dy}.jsonl")
        return types.SimpleNamespace(state=State(d), cfg=types.SimpleNamespace(state_dir=d))
    mmr = lambda rid, st, fn, ok, fl: RunRecord(rid, "MAA", "arknights", datetime.fromisoformat(st), datetime.fromisoformat(fn), ok, fl, {"in_game": False} if fl == LOGIN else {})
    emm = meng(); hm = mmr("2026-10-02/arknights/MAA-20-18-59", "2026-10-03T00:19:45+08:00", "2026-10-03T00:19:46+08:00", False, LOGIN)
    mm = mmr("2026-10-03/arknights/MAA-05-00-02", "2026-10-03T09:00:50+08:00", "2026-10-03T09:01:20+08:00", False, LOGIN)
    makeup._write_marker(emm.cfg.state_dir, "2026-10-03", {"MAA": {"dispatched_at": "2026-10-03T01:40:00+08:00", "result": makeup.DISPATCHED, "tries": 1}})
    mko = mmr("2026-10-03/arknights/MAA-makeup", "2026-10-03T01:41:00+08:00", "2026-10-03T02:00:00+08:00", True, [])
    makeup.on_record(emm, mko); makeup.after_outcome(emm, mko, None)
    yr_, tr_ = {x["run_id"]: x for x in emm.state.read_ledger("2026-10-02")}, {x["run_id"]: x for x in emm.state.read_ledger("2026-10-03")}
    check("cross-midnight ledger",
          (bool(makeup.maa_work_done(meng(), hm)), makeup.maa_work_done(meng(("2026-10-02",)), mm),
           len([k for k, v in tr_.items() if (v.get("raw") or {}).get("makeup_ok")]), len([k for k, v in yr_.items() if (v.get("raw") or {}).get("makeup_ok")]),
           bool((yr_["2026-10-02/arknights/MAA-17-30-03"].get("raw") or {}).get("makeup_ok"))), (True, "", 4, 6, False))


def _part_hand_started_and_outcome_revert():
    """Hand-started retry/runs tracking, trigger.read/dispatches, and makeup outcome-undone marker revert."""
    TMP = tmpdir(); AUTOMAS, HIST = TMP / "AUTO-MAS", TMP / "history"; write_mas_yaml(AUTOMAS, scripts=[], queues=[]); (AUTOMAS / "debug").mkdir(); HIST.mkdir(); _env(TMP, ARK_AUTOMAS_DIR=str(AUTOMAS))
    from ark_relay.core import collector, texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import handle, makeup, outcome, report, runwatch, trigger

    FX, RDAY, TASK = _fx("hand-started-1016"), "2026-10-16", "c6d40887-2c99-43e7-9bbf-a94f9bf49d6d"
    TODAY = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"); mv = lambda b: b.replace(RDAY.encode(), TODAY.encode())
    (AUTOMAS / "debug" / "app.log").write_bytes(mv((FX / "app.log").read_bytes())); (TMP / "data").mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(TMP / "data" / "history.db")
    con.execute("CREATE TABLE records (id TEXT PRIMARY KEY, time TEXT NOT NULL, timestamp REAL NOT NULL, date TEXT NOT NULL, username TEXT NOT NULL, script_name TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL, data TEXT NOT NULL, log_path TEXT, log_text_fallback TEXT, storage_errors TEXT NOT NULL)")
    for idx, jf in enumerate(sorted((FX / "history" / RDAY / "endfield").glob("*.json")), 1):
        msg = json.loads(jf.read_text(encoding="utf-8")).get("maaend_result", ""); dt4 = datetime(*map(int, TODAY.split("-")), *map(int, jf.stem.removeprefix("MaaEnd-").split("-")), tzinfo=timezone(timedelta(hours=4)))
        rid = f"hs1016-{idx:04d}-0000-0000-000000000000"; rel = f"{TODAY}/{rid}/0.log"; lp = HIST / rel; lp.parent.mkdir(parents=True, exist_ok=True); lp.write_bytes(mv(jf.with_suffix(".log").read_bytes()))
        con.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (rid, dt4.isoformat(), dt4.timestamp(), TODAY, "endfield", "MaaEnd", "ok" if msg == "Success!" else "error", msg, "{}", rel, "", "[]"))
    con.commit(); con.close()

    class DNotes:
        def __init__(self): self.sent, self.down = [], False
        def send(self, t, b="", **kw):
            if self.down: return ["企业微信机器人 超时"]
            self.sent.append((t, b, kw.get("alert", False))); return []
    KEY, dispatched = ("MaaEnd", "endfield"), []; FIRST, SECOND, THIRD = (f"{TODAY}/endfield/MaaEnd-{s}" for s in ("09-21-28", "09-23-36", "09-53-33"))
    # 10-16 13:21:27 有人在 AUTO-MAS 上手点的那个任务，按中继从运行快照记下的样子（trigger=manual）放进每个引擎的状态目录
    SEEN = json.dumps({"open": [], "tasks": {TASK: {"trigger": "manual", "mode": "AutoProxy", "first": f"{TODAY}T13:21:27.412+08:00", "last": f"{TODAY}T14:11:40.729+08:00"}}})
    seen = lambda e: (_write(Path(e.cfg.state_dir) / trigger.TASKS_FILE, SEEN), trigger._SEEN.pop(str(e.cfg.state_dir), None), e)[2]
    bld = lambda sd=None: seen(((e := _engine(DNotes(), automas_dir=AUTOMAS, history_dir=HIST, **({"state_dir": sd} if sd else {}))), setattr(e, "_verify_outcome", lambda r: None), setattr(e, "_archive_maaend_evidence", lambda r: None), e)[3])
    alrm = lambda e: [(t, b) for t, b, a in e.notifier.sent if a]; hid = lambda e: e._pending[KEY].run_id if KEY in e._pending else None
    recs_of = lambda *st: [r for r in collector.scan(HIST, set()) if not st or r.run_id.rsplit("/", 1)[-1].removeprefix("MaaEnd-") in st]

    with _swap(handle, _ship_evidence=lambda e, r: "", _weekly_gates=lambda e, r: None, _push_unverified=lambda e, r: None), _swap(makeup, _dispatch=lambda s: (dispatched.append(s), (True, "ok"))[1], _kill_game=lambda: None):
        recs = recs_of(); e = bld()
        for r in recs: handle._handle(e, r)
        e._flush_pending(); makeup.maybe_run(e)
        es = bld(); r1, r2, r3 = recs_of(); handle._handle(es, r1); s1 = (hid(es), alrm(es), makeup.candidates(es), makeup.holding(es, es._pending[KEY]))
        handle._handle(es, r2); s2 = (hid(es), alrm(es)); handle._handle(es, r3); s3 = (KEY in es._pending, [t for t, _ in alrm(es)]); es._flush_pending()
        ef = bld()
        for r in recs_of("09-21-28", "09-23-36"): handle._handle(ef, r)
        pa = alrm(ef); ef._flush_pending(); makeup.maybe_run(ef); gf = alrm(ef); bf = gf[0][1]
        er = bld(); rng = {"MaaEnd"}; er._script_running = lambda n: n in rng; er._scripts_running = lambda: bool(rng); handle._handle(er, recs_of("09-21-28")[0]); er._flush_pending(); hr = (KEY in er._pending, alrm(er)); rng.clear(); er._flush_pending()
        ed = bld()
        for r in recs_of("09-21-28", "09-23-36"): handle._handle(ed, r)
        ed.notifier.down = True; ed._flush_pending(); makeup.maybe_run(ed); dst = (alrm(ed), hid(ed), list(dispatched), [r.run_id for r in ed._pending.values() if not makeup.holding(ed, r)])
        ed2 = bld(ed.cfg.state_dir); ed2t = (ed2._pending.get(KEY).raw if KEY in ed2._pending else {}).get("hand_started"); ed2._flush_pending(); ed2._flush_pending()
        eu = bld(); eu._verify_outcome = lambda r: "MaaEnd 这一轮有 1 项没干成" if r.ok else None
        for r in recs_of(): handle._handle(eu, r)
        eu._flush_pending()
        sched = lambda hh, mm, ok: RunRecord(f"{TODAY}/endfield/MaaEnd-{hh:02d}-{mm:02d}-00", "MaaEnd", "endfield", (t0 := datetime.now(tz=SERVER_TZ).replace(hour=hh, minute=mm, second=0, microsecond=0)), t0 + timedelta(minutes=20), ok, [] if ok else ["协议空间"], {})
        hal = lambda e_: [(t, b) for t, b in alrm(e_) if b.startswith(texts.HAND_STARTED_NOTE)]
        sh_r = []
        for qd in (True, False):
            for ok in (False, True):
                eq = bld(); rq = {"MaaEnd"} if qd else set(); eq._script_running = lambda n: n in rq
                for r in recs_of("09-21-28", "09-23-36"): handle._handle(eq, r)
                eq.notifier.down = not qd; eq._flush_pending(); eq.notifier.down = False; s = sched(14, 40, ok); handle._handle(eq, s); gh, ha_ = hal(eq), hid(eq); rq.clear()
                for _ in range(3): eq._flush_pending(); makeup.maybe_run(eq)
                sh_r.append(([t for t, _ in gh], all(w in gh[0][1] for w in ("转交委托", "选剑演武", "基质刷取")), ha_ == (None if ok else s.run_id), len(hal(eq))))
        eu2 = bld()
        for r in recs_of("09-21-28", "09-23-36"): handle._handle(eu2, r)
        eu2.notifier.down = True; eu2._flush_pending(); handle._handle(eu2, sched(14, 40, False)); qu = [x[2] for x in eu2._unsent_unresolved]; eu2.notifier.down = False; eu2._flush_pending()
        from ark_relay.features import shutdown  # noqa: PLC0415
        check("快照 trigger=manual、不是中继派的：账本记成人开的、不补跑、这一轮按手动留机",
              ({x.get("raw", {}).get("hand_started") for x in e.state.read_ledger(TODAY)}, makeup.candidates(e), dispatched,
               shutdown._last_round_manual(e, datetime.now(tz=SERVER_TZ), e.state.read_ledger(TODAY))), ({TASK}, [], [], True))
        check("hand-started 10-16 retry & shift interaction",
              (([r.run_id for r in recs], [(r.ok, r.raw.get("maaend_result")) for r in recs]),
               ([x.get("raw", {}).get("hand_started") for x in e.state.read_ledger(TODAY)], [t for t, _ in alrm(e)], dict(e._pending), hasattr(e, "_recovered"), dispatched, makeup.read_marker(e.cfg.state_dir, TODAY)),
               (s1, s2, s3, len(alrm(es))), (pa, [t for t, _ in gf], bf.splitlines()[:1], all(w in bf for w in ("转交委托", "选剑演武", "基质刷取")), "游戏启动失败" in bf, dict(ef._pending)),
               (hr, [(t, b.splitlines()[0]) for t, b in alrm(er)], dst, ed2t, [(t, b.splitlines()[0]) for t, b in alrm(ed2)]),
               ([t for t, _ in alrm(eu)], dict(eu._pending), sh_r, qu, len(hal(eu2)))),
              (([FIRST, SECOND, THIRD], [(False, "游戏启动失败"), (False, "MaaEnd 部分任务执行失败: 🚚转交委托、🗡️选剑演武、🎱基质刷取"), (True, "Success!")]),
               ([TASK] * 3, [texts.self_healed("MaaEnd")], {}, False, [], {}), ((FIRST, [], [], False), (SECOND, []), (False, [texts.self_healed("MaaEnd")]), 1),
               ([], [texts.failed("MaaEnd")], [texts.HAND_STARTED_NOTE], True, False, {}),
               ((True, []), [(texts.failed("MaaEnd"), texts.HAND_STARTED_NOTE)], ([], SECOND, [], [SECOND]), TASK, [(texts.failed("MaaEnd"), texts.HAND_STARTED_NOTE)]),
               ([texts.self_healed("MaaEnd"), texts.ROUND_INCOMPLETE], {}, [([texts.failed("MaaEnd")], True, True, 1)] * 4, [SECOND], 1)))

        # 2. trigger.read (the tasks the relay remembered from runtime-snapshot), manual vs timed vs relay-dispatched,
        # timeouts, corrupt dispatch
        def seen(m68="manual"):
            (TMP / "state").mkdir(exist_ok=True)
            _write(TMP / "state" / trigger.TASKS_FILE, json.dumps({"open": ["0000aaaa-1111-2222-3333-444455556666"], "tasks": {
                "e715210d-7445-4ff4-97c4-642e1a55afe7": {"trigger": "timed", "mode": "AutoProxy", "first": "2026-09-25T21:30:00.780+08:00", "last": "2026-09-25T22:01:10+08:00"},
                "68b6e221-419d-444b-aff7-8643822c64ce": {"trigger": m68, "mode": "AutoProxy", "first": "2026-10-03T00:19:50.991+08:00", "last": "2026-10-03T00:40:01+08:00"},
                "0000aaaa-1111-2222-3333-444455556666": {"trigger": "manual", "mode": "AutoProxy", "first": "2026-10-03T01:00:00.100+08:00", "last": "2026-10-03T01:00:00.100+08:00"}}}))
            trigger._SEEN.clear()
        seen()
        at = lambda d, h, m, s=0: datetime(2026, 9 if d == 25 else 10, d, h, m, s, tzinfo=SERVER_TZ)
        rh = lambda rid, st, ok=False: RunRecord(rid, "MAA", "arknights", st, st.replace(minute=st.minute + 5), ok, [] if ok else ["自动肉鸽"], {})
        bh = lambda: ((TMP / "state").mkdir(exist_ok=True), (e_ := _engine(_Notes2(), idle=False, state_dir=TMP / "state")), setattr(e_, "_verify_outcome", lambda r: None), e_)[3]
        tks = trigger.read(TMP / "state")
        both = [trigger.Task("aaaa0000-0000-0000-0000-000000000001", "AutoProxy", "timed", at(4, 9, 0, 0)),
                trigger.Task("bbbb0000-0000-0000-0000-000000000002", "AutoProxy", trigger.MANUAL, at(4, 9, 10, 0))]
        eh = bh(); rm = rh("m1", at(3, 0, 20)); eh._handle(rm); elm = makeup.eligible(rm, now=at(3, 0, 30)); eh._flush_pending()
        eh_hs = [x.get("raw", {}).get("hand_started", "")[:8] for x in eh.state.read_ledger("2026-10-03")]
        es1 = bh(); es1._handle(rh("s1", at(25, 21, 31))); trigger.note_dispatch(TMP / "state", "队列 晚班", now=at(3, 0, 59, 58))
        er1 = bh(); er1._handle(rh("r1", at(3, 1, 1))); eu1 = bh(); eu1._verify_outcome = lambda r: "MAA 这一轮有 1 项没干成"; eu1._handle(rh("m2", at(3, 0, 25), ok=True))
        efx = bh(); efx._handle(rh("s2", at(3, 0, 10).replace(day=2, hour=21, minute=31))); hadf = ("MAA", "arknights") in efx._pending; efx._handle(rh("m3", at(3, 0, 30), ok=True))
        et = bh(); runwatch.check_timeouts(et, [runwatch.Timeout(at(3, 0, 29), "MAA", "运行超时", 1, 3, at(3, 0, 20))], at(3, 0, 30))
        seen("timed")
        runwatch.check_timeouts(et, [runwatch.Timeout(at(3, 0, 29, 30), "MAA", "运行超时", 2, 3, at(3, 0, 20))], at(3, 0, 30))
        seen()
        nts_r = [runwatch._not_the_shift(et, {"taskId": tid}) for tid in ("68b6e221-419d-444b-aff7-8643822c64ce", "e715210d-7445-4ff4-97c4-642e1a55afe7", "deadbeef", "0000aaaa-1111-2222-3333-444455556666")]
        (TMP / "state" / trigger.TASKS_FILE).unlink(); trigger._SEEN.clear(); en = bh(); en._handle(rh("x1", at(3, 0, 20)))
        with _cap(trigger.log) as wt:
            sdt = tmpdir(); g0 = trigger._read_dispatches(sdt); _write(sdt / trigger.DISPATCH_FILE, '[{"at": "2026-10-0'); gb = [trigger._read_dispatches(sdt) for _ in range(3)]
            w1_ = len([ln for ln in wt.lines if "当成有人手动开的" in ln]); _write(sdt / trigger.DISPATCH_FILE, "[]"); trigger._read_dispatches(sdt); _write(sdt / trigger.DISPATCH_FILE, "{bad"); trigger._read_dispatches(sdt); w2_ = len(wt.lines)
        check("trigger / manual vs scheduled / timeouts / dispatch corrupt",
              (([t.source for t in tks], tks[1].ended, tks[0].ended, [t.id[:8] for t in trigger.tasks_at(tks, at(3, 0, 20))], [t.source for t in trigger.tasks_at(tks, at(25, 21, 31))], len(trigger.tasks_at(both, at(4, 9, 20))), trigger.hand_started_at(both, at(4, 9, 20), TMP / "state"), trigger.hand_started_at(both[1:], at(4, 9, 20), TMP / "state").id[:4]),
               (elm, ("MAA", "arknights") in eh._pending, [(t, a) for t, _, a in eh.notifier.sent], eh.notifier.sent[-1][1].splitlines()[:1], eh_hs, ("MAA", "arknights") in es1._pending, ("MAA", "arknights") in er1._pending,
                [(t, a) for t, _, a in eu1.notifier.sent], eu1.notifier.sent[-1][1].startswith(texts.HAND_STARTED_NOTE), hadf, ("MAA", "arknights") in efx._pending, [(t, a) for t, _, a in efx.notifier.sent[-1:]], efx.notifier.sent[-1][1].splitlines()[:1]),
               ([a for _, _, a in et.notifier.sent], et.notifier.sent[0][1].startswith(texts.HAND_STARTED_NOTE), et.notifier.sent[1][1].startswith(texts.HAND_STARTED_NOTE), nts_r, ("MAA", "arknights") in en._pending, g0, gb, w1_, w2_)),
              ((["timed", "manual", "manual"], at(3, 0, 40, 1), at(25, 22, 1, 10), ["68b6e221"], ["timed"], 2, None, "bbbb"),
               (False, False, [(texts.failed("MAA"), True)], [texts.HAND_STARTED_NOTE], ["68b6e221"], True, True, [(texts.ROUND_INCOMPLETE, True)], True, True, False, [(texts.failed("MAA"), True)], [texts.hand_fixed_note("00:30")]),
               ([True, True], True, False, [True, False, False, False], True, [], [[], [], []], 1, 2)))

        # 3. Outcome-undone reverts makeup marker (OK -> FAILED) + crash replay + passing control
        MM = {"instances": [{"controllerName": "Win32", "tasks": [{"id": "1", "taskName": "FarmEssence", "enabled": True}]}]}
        atm = lambda h, m: datetime.fromisoformat(f"{TODAY}T{h:02d}:{m:02d}:00+08:00").astimezone(SERVER_TZ)
        bm = lambda: ((r := tmpdir()), _write(r / "data" / "sid" / "Default" / "ConfigFile" / "mxu-MaaEnd.json", json.dumps(MM)),
                      (e_ := _engine(_Notifier(), automas_dir=r, maaend_dir=None, history_dir=None)), setattr(e_, "_archive_maaend_evidence", lambda x: None), setattr(e_, "_maintenance_today", lambda g: False), e_)[2]
        rmk = lambda sc, st, ok=False, fl=None, rw=None: RunRecord(f"{TODAY}/{'arknights' if sc == 'MAA' else 'endfield'}/{sc}-{st:%H-%M-%S}", sc, "arknights" if sc == "MAA" else "endfield", st, st + timedelta(minutes=10), ok, list(fl or []), dict(rw or {}))
        for sc, gm, fl, rw, mkrw, undone, item, wl in (
            ("MaaEnd", "终末地", ["基质刷取"], None, {"tasks_done": ["基质刷取"], "tasks_evidence": {"基质刷取": "x"}}, outcome.verdict([outcome.Check("基质刷取 真的刷了", False, "日志里没有刷基质", key="基质刷取")], "MaaEnd"), "基质刷取", None),
            ("MAA", "明日方舟", ["开始唤醒"], {"maa_unreachable": True}, None, outcome.verdict([outcome.Check("基建换班", False, "日志里没有换班")], "MAA"), "基建换班", "明日方舟失败后自动补跑，还是没成（跑完了但没干完：基建换班）")):
            ev = bm(); fail = rmk(sc, atm(9, 5), fl=fl, rw=rw); handle._handle(ev, fail); ev._flush_pending(); mkr = makeup.maybe_run(ev, atm(10, 5))
            ev._verify_outcome = lambda r, m=undone: m; handle._handle(ev, rmk(sc, atm(10, 6), ok=True, rw=mkrw))
            ent = makeup.read_marker(ev.cfg.state_dir, TODAY)[sc]; fr = {x["run_id"]: x for x in ev.state.read_ledger(TODAY)}[fail.run_id]; tl = report._makeup_tech_line(ev.cfg.state_dir, TODAY)
            am = handle.after_makeup(ev, fail, atm(10, 20)); pb = list(ev._pending); ev._flush_pending()
            check(f"revert {sc}", (mkr, ent["result"], ent["note"], (fr.get("raw") or {}).get("makeup_ok"), report.makeup_line(ev.cfg.state_dir, TODAY), f"还是没成（跑完了但没干完：{item}）" in tl and "走通了" not in tl, (tl == wl if wl else True), texts.plain(tl), am, pb, [t for t, _, a in ev.notifier.sent if a], dict(ev._pending)),
                  (True, makeup.FAILED, f"跑完了但没干完：{item}", None, "", True, True, [], (handle.UNRESOLVED, "补跑也没成"), [(sc, fail.user)], [texts.unresolved_undone(gm, "早班"), texts.unresolved(gm, "早班")], {}))
        e3 = bm(); makeup._write_marker(e3.cfg.state_dir, TODAY, {"MaaEnd": {"dispatched_at": atm(10, 5).isoformat(), "result": makeup.DISPATCHED, "tries": 1, "tasks": [makeup.WHOLE_MAAEND], "prep_note": "背包满了，但找不到存放背包"}})
        r3m = rmk("MaaEnd", atm(10, 6), ok=True); makeup.on_record(e3, r3m); makeup._TIE_UP.pop(r3m.run_id, None); makeup.after_outcome(e3, r3m, outcome.verdict([outcome.Check("基质刷取", False, "被重置了", kind=outcome.SETTINGS)], "MaaEnd")); ent3 = makeup.read_marker(e3.cfg.state_dir, TODAY)["MaaEnd"]
        e4 = bm(); handle._handle(e4, rmk("MAA", atm(9, 5), fl=["开始唤醒"], rw={"maa_unreachable": True})); e4._flush_pending(); makeup.maybe_run(e4, atm(10, 5)); e4._verify_outcome = lambda r: None; handle._handle(e4, rmk("MAA", atm(10, 6), ok=True)); n4 = len(e4.notifier.sent); e4._flush_pending()
        check("crash replay revert & passing control",
              (ent3["result"], "设置被重置成默认值：基质刷取" in ent3["note"], "背包满了" in ent3["note"], texts.plain(report.makeup_line(e3.cfg.state_dir, TODAY)),
               makeup.read_marker(e4.cfg.state_dir, TODAY)["MAA"]["result"], dict(e4._pending), [t for t, _, a in e4.notifier.sent if a], len(e4.notifier.sent) == n4),
              (makeup.FAILED, True, True, [], makeup.OK, {}, [texts.makeup_passed("明日方舟", "早班")], True))


def _part_oss_and_preaudit_p0_p1():
    """OSS (polib, structlog redaction, tenacity, Kuro widget) + pre-audit P0/P1 (tech_dir, urlopen, watchdog, queues)."""
    from ark_relay import __main__ as relay_main
    from ark_relay.core import notify, statestore, texts, watch
    from ark_relay.features import activity, ak_activity, commands as _cmds, needtable, outcome, queues

    po = '\ufeffmsgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n#, fuzzy\nmsgid "Fuzzy Task"\nmsgstr "模糊任务"\n\n#~ msgid "Old Task"\n#~ msgstr "旧任务"\n\nmsgid ""\n"Forgery "\n"Challenge"\nmsgstr "凝素领域"\n'
    pairs, zh = dict(outcome.po_pairs(po)), _okww_zh(po)
    buf, rh = io.StringIO(), _LogGrab(); sh = logging.StreamHandler(buf); sh.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    lg = logging.getLogger("ark.test_makeup"); op, ol = lg.propagate, lg.level; lg.setLevel(logging.INFO); lg.propagate = False; lg.addHandler(sh); lg.addHandler(rh)
    try:
        relay_main._configure_structlog(); slog = relay_main.get_struct_logger("ark.test_makeup")
        slog.info("同步配置 %s", "完成", token="sec999", url="https://qyapi.weixin.qq.com/send?key=abc123")
        slog.info("GET %s", "https://x.cn/a?pin=PIN_U4&foo=1"); slog.info("Header Authorization: Bearer BEARER_S5 与普通中文")
        slog.info('{"token":"JSON_TOK_6","secret":"JSON_SEC_7","pin":"JSON_PIN_8","Authorization":"Bearer JSON_B9"}')
        slog.info("请求失败 token=ABC123，准备重试 pin=998877后续正文 monkey=keep spin=ok")
        slog.info("嵌套容器", payload={"nested": [{"secret": "NEST_SEC_1", "note": "Bearer NEST_B2，不吞"}]}, items=("pin=TUP_PIN_3", "正常"))
        try: raise RuntimeError("boom token=EXC_TOK_99 secret=EXC_SEC_99 Authorization: Bearer EXC_BEARER_99 pin=EXC_PIN_99")
        except RuntimeError: slog.exception("调用异常", extra={"ark_title": "告警标题", "token": "EXTRA_TOK_7"})
    finally: lg.removeHandler(sh); lg.removeHandler(rh); lg.propagate, lg.level = op, ol
    ren, pj, er = buf.getvalue(), json.loads(rh.records[3].getMessage()), rh.records[-1]
    secs = ("sec999", "abc123", "PIN_U4", "BEARER_S5", "JSON_TOK_6", "JSON_SEC_7", "JSON_PIN_8", "JSON_B9", "ABC123", "998877", "NEST_SEC_1", "NEST_B2", "TUP_PIN_3", "EXC_TOK_99", "EXC_SEC_99", "EXC_BEARER_99", "EXC_PIN_99", "EXTRA_TOK_7")
    urls, sw = [], {"storeEnergyData": {"cur": 10, "total": 480}, "weeklyData": {"cur": 160, "total": 160}}
    w = activity.fetch_wuwa_widget("did-1", "tok-1", opener=_kuro(dict(sw, serverTime=1, energyData={"cur": 120, "total": 240}, livenessData={"cur": 80, "total": 100}), dict(sw, serverTime=int(time.time()), energyData={"cur": 40, "total": 240}, livenessData={"cur": 100, "total": 100}), seen=urls))
    chk = [outcome.Check("每日活跃满 100", False, "今天活跃 80 分", key=outcome.DAILY_ACTIVITY_KEY, data={"points": 80})]
    with _swap(activity, fetch_wuwa_widget=lambda d, t: {"activity": 100, "activity_max": 100, "waveplates": 40, "waveplates_max": 240, "server_time": int(time.time())}):
        activity.morning(_act_eng(tmpdir("kuro-act-")), types.SimpleNamespace(run_id="r1"), "2026-11-28 09:05:00,000 INFO x y: used all stamina", chk)

    rt, ns_ = tmpdir("b2-d-"), tmpdir("b2-n-") / "state"; ns_.mkdir()
    @functools.wraps(urllib.request.urlopen)
    def wrap_u(*a, **k): return urllib.request.urlopen(*a, **k)
    class RedirH(BaseHTTPRequestHandler):
        def do_GET(self): self.send_response(301 if self.path == "/hop1" else 307); self.send_header("Location", "/hop2" if self.path == "/hop1" else "http://overseas-blocked.invalid/secret"); self.end_headers()
        def log_message(self, *a): pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirH); srv.daemon_threads = True; stt = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True); stt.start()
    oal, blk = needtable.is_allowed_domestic_url, ""
    try:
        with _swap(needtable, is_allowed_domestic_url=lambda u: u.startswith(f"http://127.0.0.1:{srv.server_address[1]}/") or oal(u)):
            try: needtable.open_domestic_url(f"http://127.0.0.1:{srv.server_address[1]}/hop1", timeout=3, opener=functools.partial(urllib.request.urlopen))
            except needtable.ForbiddenOverseasError as exc: blk = str(exc)
    finally: srv.shutdown(); srv.server_close(); stt.join(2.0)

    wdir = tmpdir("b5-w-") / "watched"; wdir.mkdir(); wake, sev = threading.Event(), threading.Event()
    with _swap(watch, _WATCHDOG_CHECK_S=0.04, _WATCHDOG_REBUILD_DELAY_S=0.05):
        sok, c1 = watch.start(wdir, wake, stop_event=sev), watch.active_count(); sub = wdir / "nested"; sub.mkdir(); wake.clear(); (sub / "a.txt").write_text("1", encoding="utf-8"); w1 = wake.wait(2.0)
        shutil.rmtree(wdir); time.sleep(0.08); wdir.mkdir(); time.sleep(0.18); wake.clear(); (wdir / "after.txt").write_text("2", encoding="utf-8"); w2 = wake.wait(2.0); sn = watch.stop(wdir, timeout=2.0); c0 = watch.active_count()
    with _swap(_cmds, _mas=lambda *a, **k: (_ for _ in ()).throw(ConnectionRefusedError("down"))):
        qr_r = []
        for i, rc in enumerate(("null", '["a"]', '{"instances":"bad"}', '{"instances":[123,null,{"uid":"Q1"}],"Q1":"bad"}', '{"instances":[{"uid":"Q1"}],"Q1":{"Info":"bad"}}')):
            qr = tmpdir(f"b6-{i}-"); _write(qr / "config" / "QueueConfig.json", rc); qr_r.append(queues.apply(qr, "早班", enabled=False)[0])
    check("OSS & pre-audit P0/P1",
          (((pairs.get("Forgery Challenge"), "Fuzzy Task" in pairs, "Old Task" in pairs), (zh.get("Forgery Challenge"), "Fuzzy Task" in zh)),
           ([s for s in secs if s in ren], all(w in ren for w in ("token=***", "key=***", "token=***，准备重试", "pin=***后续正文", "monkey=keep", "spin=ok", "，不吞", "Traceback")),
            (pj["token"], pj["secret"], pj["pin"], pj["Authorization"]), (bool(er.exc_info), er.exc_info[0] is RuntimeError, getattr(er, "ark_title", ""), getattr(er, "token", ""), "EXC_TOK_99" not in str(er.exc_info[1]))),
           ((ak_activity._transient(ssl.SSLError("tls")), ak_activity._transient(needtable.ForbiddenOverseasError("x")), ak_activity._transient(urllib.error.HTTPError("u", 404, "x", {}, None)), ak_activity._transient(urllib.error.HTTPError("u", 503, "x", {}, None))),
            (needtable._is_retryable_needtable_error(needtable.ForbiddenOverseasError("x")), needtable._is_retryable_needtable_error(urllib.error.HTTPError("u", 404, "x", {}, None)), needtable._is_retryable_needtable_error(urllib.error.HTTPError("u", 503, "x", {}, None)))),
           (activity.fetch_wuwa_widget("", ""), (w["role_id"], w["activity"], w["waveplates"], len(urls)), all(needtable.is_allowed_domestic_url(u) for u in urls), chk[0].ok, texts.plain(chk[0].detail)),
           (statestore.tech_dir(rt), statestore.tech_dir(ns_), [notify.is_real_urlopen(f) for f in (urllib.request.urlopen, functools.partial(urllib.request.urlopen), functools.partial(functools.partial(urllib.request.urlopen, cafile=None)), wrap_u, urllib.request.build_opener().open, lambda r, timeout=None: None, functools.partial(lambda r, timeout=None: None))], bool(blk)),
           ((sok, c1, w1, w2, sn, c0), qr_r)),
          ((("凝素领域", False, False), ("凝素领域", False)), ([], True, ("***",) * 4, (True, True, "告警标题", "***", True)),
           ((True, False, False, True), (False, False, True)), (None, ("1001", 100, 40, 3), True, True, []),
           (rt.resolve() / "tech", ns_.resolve().parent / "tech", [True, True, True, True, True, False, False], True), ((True, 1, True, True, 1, 0), [False] * 5)))


def _part_preaudit_p2_p3():
    """Pre-audit P2/P3: polib adjacent fuzzy, Kuro stale cache, UIA COM, healthcheck DB, shutdown/winproc/trigger/banners."""
    from ark_relay.core import config, desktop, texts, winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateCorruptError, StateStore
    from ark_relay.features import activity, banners, collect_retry, outcome, shutdown, trigger

    adj = 'msgid "CleanFirst"\nmsgstr "第一条干净"\n#, fuzzy\nmsgid "DirtyMiddle"\nmsgstr "中间模糊"\nmsgid "CleanLast"\nmsgstr "最后\\r\\n干净"\n#, fuzzy\n#~ msgid "Obsolete"\n#~ msgstr "废弃"\nmsgid "AfterObsolete"\nmsgstr "废弃后干净"\n'
    wp = [("CleanFirst", "第一条干净"), ("CleanLast", "最后\r\n干净"), ("AfterObsolete", "废弃后干净")]
    ref_m = datetime(2026, 11, 29, 9, 10, tzinfo=SERVER_TZ)
    tss = [int(datetime(2026, 11, d, h, m, tzinfo=SERVER_TZ).timestamp()) for d, h, m in ((28, 22, 0), (29, 3, 50), (29, 9, 5))]
    mkk = lambda ts: _kuro(dict({"energyData": {"cur": 40, "total": 240}, "storeEnergyData": {"cur": 0, "total": 480}, "livenessData": {"cur": 100, "total": 100}, "weeklyData": {"cur": 160, "total": 160}}, **({} if ts is None else {"serverTime": ts})), None, server="s1")
    wok = activity.fetch_wuwa_widget("d", "t", opener=mkk(tss[2]), now=ref_m)
    mr_r = []
    for bw in ({"activity": 100, "activity_max": 100}, {"activity": 100, "activity_max": 100, "server_time": int((datetime.now(tz=SERVER_TZ) - timedelta(days=1)).timestamp())}):
        sda = tmpdir("p2-2-") / "state"; sda.mkdir(); chm = [outcome.Check("每日活跃满 100", False, "今天活跃 80 分", key=outcome.DAILY_ACTIVITY_KEY, data={"points": 80})]
        rm = types.SimpleNamespace(run_id="r-stale", started=datetime.now(tz=SERVER_TZ), finished=datetime.now(tz=SERVER_TZ))
        with _swap(activity, fetch_wuwa_widget=lambda d, t, _w=bw: dict(_w), next_queue_time=lambda d, a: datetime.now(tz=SERVER_TZ) + timedelta(hours=2)):
            activity.morning(_act_eng(sda), rm, "2026-11-29 09:05:00,000 INFO x y: used all stamina", chm)
        mr_r.append(("库街区核验" in chm[0].detail, activity.read(sda, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")).get("result")))

    ev, ures = [], []
    class FInit:
        def __enter__(self): ev.append("enter"); return self
        def __exit__(self, *a): ev.append("exit"); return False
    class BInit:
        def __enter__(self): raise OSError("COMError -2147417850")
        def __exit__(self, *a): return False
    btn = types.SimpleNamespace(Name="开始更新", ControlTypeName="ButtonControl", IsEnabled=True, GetChildren=lambda: [], GetInvokePattern=lambda: types.SimpleNamespace(Invoke=lambda: ev.append("invoke")))
    rc = types.SimpleNamespace(GetChildren=lambda: (ev.append("enum"), [types.SimpleNamespace(Name="鸣潮启动器", ControlTypeName="WindowControl", ClassName="LauncherWnd", IsEnabled=True, GetChildren=lambda: [btn])])[1])
    wt = threading.Thread(target=lambda: ures.append(desktop.uia_click_button(None, "开始更新", uia=types.SimpleNamespace(UIAutomationInitializerInThread=FInit, GetRootControl=lambda: rc)))); wt.start(); wt.join(3.0)
    okb, msgb = desktop.uia_click_button(None, "开始更新", uia=types.SimpleNamespace(UIAutomationInitializerInThread=BInit, GetRootControl=lambda: rc))
    with _swap(config, IS_WINDOWS=False): nwin = desktop.uia_click_button(None, "开始更新")[1]

    hc_n = next(n for n in ast.parse((HERE.parents[1] / "scripts" / "mac" / "lib" / "healthcheck.py").read_text(encoding="utf-8")).body if isinstance(n, ast.FunctionDef) and n.name == "read_modes")
    hc_ns = {"Path": Path}; exec(compile(ast.Module(body=[hc_n], type_ignores=[]), "healthcheck.py", "exec"), hc_ns)
    hcd = tmpdir("hc-") / "state"; hcd.mkdir(); StateStore(hcd).set("modes", "debug_until", "2026-11-29T12:00:00+08:00")
    hcb = tmpdir("hcb-") / "state"; hcb.mkdir(); (hcb / "state.db").write_bytes(b"corrupt"); _write(hcb / "state.json", '{"modes":{"debug_until":"x"}}')
    gerr = "NO_ERROR"
    try: hc_ns["read_modes"](hcb)
    except StateCorruptError: gerr = "StateCorruptError"
    si, sds = [], tmpdir("sh-") / "state"; sds.mkdir()
    esh = types.SimpleNamespace(_shutdown_key=lambda n: "2026-11-29:morning", cfg=types.SimpleNamespace(report_before_shutdown=True),
                                state=types.SimpleNamespace(dir=sds, report_sent=lambda d: False, interim_sent=lambda d: False, read_ledger=lambda d: [{"run_id": "x"}], mark_interim_sent=lambda d, n: si.append((d, n))), send_daily_now=lambda mark=False: True)
    with _swap(collect_retry, maybe_run=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))): rsh = shutdown._handle_alarm_hold_side_effects(esh, datetime(2026, 11, 29, 9, 30, tzinfo=SERVER_TZ))
    ps, pok, bar = [], [], threading.Barrier(2)
    def rp(): p = banners._js_parser(); ps.append(p); bar.wait(3.0); pok.append(p.parse(b"const x = {a: 1, b: 'ok'};").root_node.type == "program")
    ts = [threading.Thread(target=rp) for _ in range(2)]
    for t in ts: t.start()
    for t in ts: t.join(3.0)
    check("pre-audit P2/P3",
          ((outcome.po_pairs(adj), _okww_zh(adj)), [activity._safe_int(x) for x in ("inf", "-inf", "nan", float("inf"), True, False, None)],
           [activity.fetch_wuwa_widget("d", "t", opener=mkk(t), now=ref_m) for t in (tss[0], tss[1], None)], (wok["activity"], wok["server_time"]), mr_r,
           (ures[0][0], ev, okb, "COM" in msgb, nwin),
           (hc_ns["read_modes"](hcd), gerr, rsh, si, [(winproc.terminate_pid(bp)[0], texts.plain(winproc.terminate_pid(bp)[1])) for bp in (True, False, "abc", None)],
            (trigger._same_task("  abcd1234  ", "abcd1234-ef56\n"), trigger._same_task("  ", "abcd1234")), len({id(p) for p in ps}), pok)),
          ((wp, dict(wp)), [None] * 7, [None, None, None], (100, tss[2]), [(False, "booked")] * 2, (True, ["enter", "enum", "invoke", "exit"], False, True, "非 Windows 环境跳过 UIA"),
           ({"debug_until": "2026-11-29T12:00:00+08:00"}, "StateCorruptError", False, [("2026-11-29", 1)], [(False, [])] * 4, (True, False), 2, [True, True])))


def _part_maa_zero_fight_makeup_1207():
    """今天最后一趟明日方舟正常收尾却一仗没打（账本 fight_state 属 ZERO_FIGHT）、关卡现在走得到：
    补跑候选，派跑前把活动关导航再补一遍，跑的是整个 MAA；理智不够、走不到、补过了、调试模式、
    后面又打过、同一轮前面失败那趟打过仗、旧账本没有 fight_state 的都不补。"""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import makeup, modes, outcome, stagegate
    now = datetime(2026, 12, 7, 21, 50, tzinfo=SERVER_TZ)
    day = "2026-12-07"

    def _mk_eng(rows, *, debug=False, already_attempted=False):
        root = tmpdir("mzf-")
        sd = root / "state"; sd.mkdir()
        if debug:
            modes.set_debug(sd, cycles=1, now=now)
        if already_attempted:
            makeup._put(sd, day, {}, "MAA", {"result": makeup.OK, "dispatched_at": now.isoformat()})
        return types.SimpleNamespace(
            _pending={}, cfg=types.SimpleNamespace(state_dir=sd, automas_dir=root / "automas", maa_dir=root / "maa"),
            state=types.SimpleNamespace(read_ledger=lambda d: list(rows) if d == day else []),
            notifier=None, scripts_running=lambda: False, _active_tasks=lambda: [])

    def _row(rid, fs, *, started="2026-12-07T21:30:32+08:00", ok=True, inc="", **raw):
        return {"run_id": rid, "script": "MAA", "user": "u1", "ok": ok, "started": started, "incomplete": inc,
                "raw": {**({"fight_state": fs} if fs else {}), **raw}}

    def _go(eng, verdict=stagegate.YES):
        healed, sent = [], []
        with _swap(stagegate, run_verdict=lambda *a, **k: (verdict, "DS-2", ""),
                   heal_planned_stages=lambda *a, **k: healed.append(k.get("sync_remote", False))), \
             _swap(makeup, _dispatch=lambda sc: (sent.append(sc) or True, "ok"), _blocked=lambda e, n: ""):
            n = len(makeup.candidates(eng, now))
            ran = makeup.maybe_run(eng, now)
            ent = makeup.read_marker(eng.cfg.state_dir, day).get("MAA", {})
            return n, ran, sent, ent.get("tasks"), ent.get("note", ""), healed[-1:], len(makeup.candidates(eng, now))

    hits = [_go(_mk_eng([_row("r0", fs, fight_count=0)])) for fs in sorted(outcome.ZERO_FIGHT)]
    no = [_go(_mk_eng(rows, **kw), v)[:3] for rows, kw, v in (
        ([_row("rs", outcome.SANITY_SHORT, maa_sanity_short={"have": 5, "cost": 18})], {}, stagegate.YES),
        ([_row("re", outcome.NO_OPEN_STAGE, fight_count=0)], {}, stagegate.NO),
        ([_row("ra", outcome.NOT_FOUGHT, fight_count=0)], {"already_attempted": True}, stagegate.YES),
        ([_row("r0", outcome.NOT_FOUGHT, fight_count=0),
          _row("r1", outcome.FOUGHT, started="2026-12-07T22:05:00+08:00", fight_count=10, sanity_spent=90, stages=["DS-2"])], {}, stagegate.YES),
        ([_row("rx", "", inc="· 理智作战实际刷了关：理智作战未刷任何关卡（Fight 任务未执行）", fight_count=0)], {}, stagegate.YES),
        ([_row("rh", outcome.NOT_FOUGHT, fight_count=0, hand_started=True)], {}, stagegate.YES))]
    dbg = _go(_mk_eng([_row("rd", outcome.NOT_FOUGHT, fight_count=0)], debug=True))
    fought_before = _go(_mk_eng([_row("f0", "", started="2026-12-07T21:10:00+08:00", ok=False, sanity_spent=30, fight_count=5),
                                 _row("f1", outcome.NOT_FOUGHT, fight_count=0)]))
    check("MAA round booked OK that fought nothing: made up once (whole MAA, stages healed first); the rest never",
          (hits, no, dbg[:3] + (dbg[4], dbg[6]), fought_before[:3] + (fought_before[4][:13],)),
          ([(1, True, ["MAA"], ["整个 MAA"], "", [True], 0)] * 2, [(0, False, [])] * 6,
           (1, False, [], "不补跑：调试模式开着", 0), (1, False, [], "不补跑：这一轮已经开始干活")))

if __name__ == "__main__":
    sys.exit(run_parts([
        _part_collect_history_db_and_main, _part_collect_blocked, _part_collect_retry_cutoff_and_robustness, _part_collect_watch,
        _part_makeup_core, _part_hand_started_and_outcome_revert, _part_oss_and_preaudit_p0_p1, _part_preaudit_p2_p3,
        _part_maa_zero_fight_makeup_1207]))
