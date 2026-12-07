"""Diagnostic evidence bundles, COS upload/concurrency, screenshots, static gates, and module table."""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast
import builtins
import contextlib
import functools
import hashlib
import hmac
import importlib
import importlib.util
import inspect
import io
import json
import logging
import os
import random
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fakes import Grab, Grab2, Lines, Notes, Notes3, Notes4, Refuses, Rows, _NoSource, _Resp, _Resp2, _stub_win32
from _parts import check, fails, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml

_SHARED = (check, fails, fx_dir, require, tmpdir)
RELAY, REPO = Path(__file__).resolve().parents[1], Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RELAY))
_QUIET = dict(SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
_TREES: dict = {}


def _stub_pywin32():
    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")


def _raised(fn, *types):
    try: fn(); return None
    except types as exc: return exc


def _relay_sources(*top):
    return sorted(p for p in (RELAY / "ark_relay").rglob("*.py") if "okww_files" not in p.parts) + [RELAY / f for f in top]


def _tree(path: Path):
    if path not in _TREES:
        t = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        _TREES[path] = t, list(ast.walk(t))
    return _TREES[path]


def _threads(*threads):
    for th in threads: th.start()
    for th in threads: th.join(timeout=5.0)


def _grabbing(logger, handler, level=None):
    was = logger.level; logger.addHandler(handler)
    if level is not None: logger.setLevel(level)
    return lambda: (logger.removeHandler(handler), logger.setLevel(was))


class _Log:
    def __init__(self): self.lines = []
    def warning(self, *a): self.lines.append(a[0] % a[1:])
    def info(self, *a): self.lines.append(a[0] % a[1:] if len(a) > 1 else a[0])
    def exception(self, *a): self.lines.append(a[0])


def _part_evidence_bundles_and_slicing():  # noqa: C901
    """MaaEnd/MAA/OK-WW bundles, volumes, live-log slicing, prune, boot stage, CLI window, daily pull."""
    _stub_pywin32()
    import boot_stages
    from ark_relay import __main__ as cli
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import evidence as ev

    # 1. MaaEnd 108-file namelist parity + _volumes split
    FX = fx_dir(Path(__file__), "fixtures") / "collect-retry-2026-09-11"
    official = json.loads((FX / "mxu-export-namelist.json").read_text(encoding="utf-8"))
    root, ALL = tmpdir() / "maaend", (0.0, 4_000_000_000.0)
    img_rank = {e["name"]: k for k, e in enumerate(e for e in official if e["name"].startswith(("on_error/", "vision/")))}
    for e in official:
        name = e["name"]
        p = root / (Path("config") / name[7:] if name.startswith("config/") else Path("debug") / name)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("wb") as f: f.write(name.encode()) if name in img_rank else f.truncate(e["size"])
        mt = 1_800_000_000 - img_rank[name] if name in img_rank else e["mtime"]; os.utime(p, (mt, mt))
    entries = ev.maaend_entries(root, ALL, max_images=None)
    vd = tmpdir() / "vol"; vd.mkdir(); rnd = random.Random(7)
    with mock.patch.object(ev, "_measure_compressed", functools.cache(ev._measure_compressed)):
        big = [(p, p.name) for k in range(4) if (p := vd / f"blob{k}.dmp").write_bytes(rnd.randbytes(10_000_000)) or True]
        txt = vd / "zeros.log"; txt.write_bytes(b"0" * 60_000_000)
        rndl = vd / "random.log"; rndl.write_bytes(rnd.randbytes(20_000_000))
        sml = vd / "small.dmp"; sml.write_bytes(rnd.randbytes(1_000_000))
        v_splits = ([len(v) for v in ev._volumes(big, ev.MAAEND_MAX_VOLUME)],
                    [len(v) for v in ev._volumes(big[:2] + [(txt, txt.name)], ev.MAAEND_MAX_VOLUME)],
                    [len(v) for v in ev._volumes(big[:1] + [(rndl, rndl.name), (sml, sml.name)], ev.MAAEND_MAX_VOLUME)])
    check("MaaEnd 108-file parity & volume splits",
          (len(entries), [n for _, n in entries], 3 if len(entries) >= 100 else 2, v_splits),
          (len(official), [e["name"] for e in official], 3, ([2, 2], [3], [2, 1])))

    # 2. bundle_maaend, prune (30d/daily/str/boot_stages), bundle_maa, bundle_okww
    mx = tmpdir() / "mx"; (mx / "debug" / "on_error").mkdir(parents=True); (mx / "config").mkdir()
    (mx / "debug" / "maafw.log").write_bytes(b"log\n" * 1000); (mx / "config" / "mxu-MaaEnd.json").write_text("{}", encoding="utf-8")
    (mx / "debug" / "on_error" / "a.png").write_bytes(b"\x89PNG" + b"\0" * 100)
    out = ev.bundle_maaend(mx, tmpdir() / "mxout", "v2.28.0-rc.1", ALL, datetime(2026, 9, 11, 12, 23, 50))
    st = tmpdir() / "st"; old_d, new_d = st / "evidence" / "old", st / "evidence" / "new"
    old_d.mkdir(parents=True); new_d.mkdir(); os.utime(old_d, (1_600_000_000,) * 2); p1 = ev.prune(st, 30)
    daily = st / "evidence" / "daily"; daily.mkdir(); old_f, new_f = daily / "relay-2026-08-01.log", daily / "relay-2026-10-13.log"
    old_f.write_text("x", encoding="utf-8"); os.utime(old_f, (1_600_000_000,) * 2); new_f.write_text("x", encoding="utf-8"); ev.prune(st, 30)
    dbt, long_ago, opened = tmpdir() / "state", time.time() - 40 * 86400, []
    oe, ne = dbt / "evidence" / "2020-01-01_x", dbt / "evidence" / "today_y"; oe.mkdir(parents=True); (oe / "a.txt").write_text("x", encoding="utf-8"); os.utime(oe, (long_ago,) * 2); ne.mkdir()
    with mock.patch.object(urllib.request, "urlopen", lambda *a, **k: (opened.append(a), (_ for _ in ()).throw(urllib.error.URLError(TimeoutError("t"))))):
        nbt, lbt = Notes(), _Log(); boot_stages._stage_evidence_sources(SimpleNamespace(state_dir=dbt), nbt, lbt)
    st_s = dbt / "evidence" / "2020-01-02_z"; st_s.mkdir(); os.utime(st_s, (long_ago,) * 2)
    check("bundle_maaend & prune & boot_stages",
          ([p.name for p in out], zipfile.ZipFile(out[0]).namelist(), ev.bundle_maaend(tmpdir() / "no", tmpdir() / "o2", "v", ALL),
           p1, new_d.exists(), old_d.exists(), old_f.exists(), new_f.exists(), daily.is_dir(),
           nbt.sent, opened, oe.exists(), ne.exists(), lbt.lines, ev.prune(str(dbt)), st_s.exists(), hasattr(ev, "check_sources"), hasattr(ev, "PINS")),
          (["MaaEnd-logs-v2.28.0-rc.1-20260911-122350-part01.zip"], ["maafw.log", "config/mxu-MaaEnd.json", "on_error/a.png"], [],
           1, True, False, False, True, True, [], [], False, True, ["清掉 1 个超过 30 天的本地证据目录"], 1, False, False, False))

    maa, ww = tmpdir() / "maa", tmpdir() / "working"
    for r in ("config/gui.json", "resource/version.json", "resource/foo_custom.json", "cache/x.png", "debug/gui.log", "debug/asst.log", "debug/report_old.zip", "debug/interface/a.png", "debug/interface/b.png"):
        p = maa / r; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"x" * 10)
    mout = ev.bundle_maa(maa, tmpdir() / "out", ALL); mnames = [p.name for p in mout]
    for r in ("logs/ok-script.log", "screenshots/a.png", "src/task/x.py"):
        p = ww / r; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"y")
    wout = ev.bundle_okww(ww, tmpdir() / "out2", ALL)
    oshot = ww / "screenshots" / "old.png"; oshot.write_bytes(b"z"); os.utime(oshot, (1_600_000_000,) * 2)
    check("bundle_maa & bundle_okww",
          (len(mout), [n.endswith("_part01.zip") for n in mnames], sorted(zipfile.ZipFile(mout[0]).namelist()),
           sorted(zipfile.ZipFile(mout[1]).namelist()), bool(re.fullmatch(r"report_\d\d-\d\d_\d\d-\d\d-\d\d_part01\.zip", mnames[0])),
           [p.name for p in wout], sorted(zipfile.ZipFile(wout[0]).namelist()), ev.bundle_okww(tmpdir() / "emp", tmpdir() / "o3", ALL),
           "screenshots/old.png" not in zipfile.ZipFile(ev.bundle_okww(ww, tmpdir() / "o4", (1_700_000_000, 4_000_000_000))[0]).namelist()),
          (2, [True, False], ["cache/x.png", "config/gui.json", "debug/asst.log", "debug/gui.log", "resource/foo_custom.json"],
           ["debug/interface/a.png", "debug/interface/b.png"], True, ["ok-ww-log.zip"], ["logs/ok-script.log", "screenshots/a.png"], [], True))

    # 3. Windowed MaaEnd, MXU .log.gz + screencap, save_and_upload + OK-WW desktop shot
    wt, gz, T = tmpdir() / "win", tmpdir() / "gz", 1_800_000_000
    for b_, subs in ((wt, ("debug/on_error", "debug/cpp-algo", "config")), (gz, ("debug/on_error/deep", "debug/vision", "debug/screencap/sub", "debug/cpp-algo", "config"))):
        for s_ in subs: (b_ / s_).mkdir(parents=True)
    def mk(rel, sz, mt, content=None, base=wt):
        p = base / rel; p.write_bytes(content if content is not None else os.urandom(sz) if sz is not None else rel.encode()); os.utime(p, (mt, mt)); return p
    for rel, mt in (("config/mxu-MaaEnd.json", T - 86400 * 30), ("debug/2026-09-10-1.log", T - 86400 * 7), ("debug/maafw.bak.old.log", T - 10800),
                    ("debug/2026-09-17-6.log", T + 60), ("debug/maafw.log", T + 200), ("debug/cpp-algo/maafw.bak.run.log", T + 100), ("debug/cpp-algo/maafw.bak.yesterday.log", T - 86400)):
        mk(rel, 1000, mt)
    same = os.urandom(500); mk("debug/on_error/a.png", 0, T + 10, same); mk("debug/on_error/b.png", 0, T + 20, same)
    for k in range(15): mk(f"debug/on_error/c{k:02d}.png", 300, T + 30 + k)
    mk("debug/on_error/old.png", 300, T - 86400 * 5); win = (T - ev.WINDOW_SLACK, T + 240 + ev.WINDOW_SLACK)
    got = [n for _, n in ev.maaend_entries(wt, win, ev.MAAEND_MAX_IMAGES)]; imgs = [n for n in got if n.startswith("on_error/")]
    for rel, mt in (("config/mxu-MaaEnd.json", T - 86400 * 30), ("debug/maa.log", T + 50), ("debug/maa.bak.1.log.gz", T + 40), ("debug/maa.bak.2.LOG.GZ", T + 41),
                    ("debug/maa.bak.0.log.gz", T - 86400), ("debug/notes.gz", T + 42), ("debug/crash.dmp", T + 43), ("debug/cpp-algo/algo.log.gz", T + 44),
                    ("debug/cpp-algo/algo.json", T + 45), ("debug/cpp-algo/algo.txt", T + 46), ("debug/on_error/e1.png", T + 10), ("debug/on_error/deep/e2.png", T + 99),
                    ("debug/vision/v1.jpg", T + 20), ("debug/screencap/a.png", T + 30), ("debug/screencap/sub/s.png", T + 60), ("debug/screencap/sub/b.png", T + 30),
                    ("debug/screencap/50%.png", T + 5), ("debug/screencap/old.png", T - 86400)):
        mk(rel, None, mt, base=gz)
    got_gz = [n for _, n in ev.maaend_entries(gz, win, max_images=None)]
    cap_gz = [n for _, n in ev.maaend_entries(gz, win, max_images=3) if n.endswith((".png", ".jpg"))]
    mk("debug/screencap/sub/dup.png", None, T + 70, b"debug/on_error/e1.png", base=gz); mk("debug/screencap/sub/dup2.png", None, T + 65, b"debug/on_error/e1.png", base=gz)
    sh_gz = [n for _, n in ev.maaend_entries(gz, win, max_images=None) if n.startswith("screencap/")]
    zgz = zipfile.ZipFile(ev.bundle_maaend(gz, tmpdir() / "gzout", "v1", win)[0])
    check("windowed MaaEnd + MXU .log.gz/screencap",
          ([n for n in got if not n.startswith("on_error/")], len(imgs), imgs[0],
           ("on_error/b.png" in imgs) + ("on_error/a.png" in imgs) <= 1 and "on_error/old.png" not in imgs,
           _raised(lambda: ev.maaend_entries(wt, None), ValueError, TypeError) is not None,
           len(ev.maaend_entries(wt, ALL, max_images=None)), len(ev.bundle_maaend(wt, tmpdir() / "wo", "v1", win)),
           got_gz, cap_gz, sh_gz[:2] + ["screencap/sub/dup2.png" in sh_gz],
           "maa.bak.1.log.gz" in zgz.namelist() and "screencap/sub/s.png" in zgz.namelist(), zgz.read("maa.bak.1.log.gz")),
          (["2026-09-17-6.log", "maafw.log", "config/mxu-MaaEnd.json", "cpp-algo/maafw.bak.run.log"], ev.MAAEND_MAX_IMAGES, "on_error/c14.png",
           True, True, 24, 1, ["crash.dmp", "maa.bak.1.log.gz", "maa.bak.2.LOG.GZ", "maa.log", "config/mxu-MaaEnd.json",
           "cpp-algo/algo.json", "cpp-algo/algo.log.gz", "on_error/e1.png", "vision/v1.jpg", "screencap/sub/s.png", "screencap/a.png", "screencap/sub/b.png", "screencap/50%25.png"],
           ["on_error/e1.png", "vision/v1.jpg", "screencap/sub/s.png"], ["screencap/sub/dup.png", "screencap/sub/s.png", False], True, b"debug/maa.bak.1.log.gz"))

    fup = lambda: SimpleNamespace(upload=lambda p: {"id": "1", "name": p.name, "page": "https://gofile.io/d/x", "size": p.stat().st_size})
    cfg_m = SimpleNamespace(state_dir=tmpdir() / "state", maaend_dir=None, maa_dir=maa, okww_dir=None, history_dir=None)
    res = ev.save_and_upload(cfg_m, "MAA", "2026-09-11/arknights/MAA-17-30-00", window=ALL, uploader=fup())
    idx_n = len((cfg_m.state_dir / "evidence" / "index.jsonl").read_text(encoding="utf-8").strip().splitlines())
    inner = zipfile.ZipFile(cfg_m.state_dir / "evidence" / "2026-09-11_arknights_MAA-17-30-00" / res["archive"]).namelist()
    okroot = tmpdir(); okw = okroot / "data" / "apps" / "ok-ww" / "working"; (okw / "logs").mkdir(parents=True)
    (okw / "logs" / "ok-script.log").write_text("2026-09-19 09:34:40 INFO stuck\n", encoding="utf-8"); os.utime(okw / "logs" / "ok-script.log", (T + 60,) * 2)
    fpng = tmpdir() / "shot.png"; fpng.write_bytes(b"\x89PNG fake")
    cfg_ok = SimpleNamespace(state_dir=tmpdir() / "state", maaend_dir=None, maa_dir=None, okww_dir=okroot, history_dir=None)
    r_ok = ev.save_and_upload(cfg_ok, "OK-WW", "2026-09-19/wuwa/OK-WW-05-16-07", window=win, uploader=fup(), screenshot=lambda: fpng)
    r_no = ev.save_and_upload(cfg_ok, "OK-WW", "2026-09-19/wuwa/OK-WW-05-16-08", window=win, uploader=fup(), screenshot=lambda: None)
    r_bm = ev.save_and_upload(cfg_ok, "OK-WW", "2026-09-19/wuwa/OK-WW-05-16-09", window=win, uploader=fup(), screenshot=lambda: (_ for _ in ()).throw(RuntimeError("no")))
    r_ma = ev.save_and_upload(cfg_m, "MAA", "2026-09-11/arknights/MAA-17-30-01", window=ALL, uploader=fup(), screenshot=lambda: fpng)
    check("save_and_upload archive/index + OK-WW desktop shot",
          (len(res["files"]), len(res["uploaded"]), res["archive"], sorted(inner), res.get("page"), idx_n, ev.bundle_for("OK-WW", cfg_m, tmpdir() / "o", ALL),
           len([n for n in r_ok["files"] if n.startswith("desktop-")]), any(n.endswith("-log.zip") for n in r_ok["files"]),
           [n for n in r_no["files"] if n.startswith("desktop-")], len(r_bm["files"]) >= 1 and not r_bm["errors"],
           [n for n in r_ma["files"] if n.startswith("desktop-")]),
          (2, 1, "MAA-2026-09-11_arknights_MAA-17-30-00.zip", sorted(res["files"]), "https://gofile.io/d/x", 1, [], 1, True, [], True, []))

    # 4. Live-log slicing + CLI evidence_window + evidence_pull --daily
    old_tz = os.environ.get("TZ")
    if hasattr(time, "tzset"): os.environ["TZ"] = "Asia/Shanghai"; time.tzset()
    try:
        at_s = lambda hms, day="2026-10-12": datetime.fromisoformat(f"{day}T{hms}+08:00").timestamp()
        loc = lambda hms, day="2026-10-12", fmt="%Y-%m-%d %H:%M:%S": datetime.fromtimestamp(at_s(hms, day)).strftime(fmt)
        go_t = lambda hms, day="2026-10-12": datetime.fromtimestamp(at_s(hms, day)).astimezone().isoformat(timespec="seconds")
        def mlines(a_, b_):
            out_, t_ = [], at_s(a_)
            while t_ <= at_s(b_):
                s = datetime.fromtimestamp(t_).strftime("%Y-%m-%d %H:%M:%S"); out_.append(f"[{s}.000][DBG][Px9200][Tx16448][Logger] line {s}"); t_ += 60
            return "\n".join(out_) + "\n"
        rlive = tmpdir() / "mlive"; dbg = rlive / "debug"
        for s_ in ("debug/on_error", "debug/cpp-algo/debug", "config"): (rlive / s_).mkdir(parents=True)
        mkl = lambda rel, tx, mt: ((p := rlive / rel).write_bytes(tx.encode("utf-8")), os.utime(p, (mt, mt)))
        lwin = ev.run_window(datetime.fromisoformat("2026-10-12T10:05:05+08:00"), datetime.fromisoformat("2026-10-12T10:58:09+08:00"))
        mkl("config/mxu-MaaEnd.json", "{}", at_s("08:00:00", "2026-09-30"))
        for fn, a_, b_, mt in (("debug/maafw.bak.2026.10.12-09.40.00.000.log", "09:20:00", "09:40:00", "09:40:00"),
                               ("debug/maafw.bak.2026.10.12-10.10.00.000.log", "09:40:00", "10:10:00", "10:10:00"),
                               ("debug/maafw.bak.2026.10.12-10.30.00.000.log", "10:10:00", "10:30:00", "10:30:00"),
                               ("debug/maafw.bak.2026.10.12-11.10.00.000.log", "10:30:00", "11:10:00", "11:10:00"),
                               ("debug/maafw.bak.2026.10.12-11.25.00.000.log", "11:10:00", "11:25:00", "11:25:00"),
                               ("debug/maafw.log", "11:25:00", "11:38:00", "11:38:12"), ("debug/cpp-algo/debug/maafw.log", "10:20:00", "11:38:00", "11:38:12")):
            mkl(fn, mlines(a_, b_), at_s(mt))
        mkl("debug/2026-10-12-3.log", f"{loc('09:58:00')} INFO a\n{loc('10:40:00')} INFO m\n{loc('11:30:00')} INFO r\n", at_s("11:38:12"))
        mkl("debug/go-service.log", f'{{"time":"{go_t("16:56:39", "2026-09-10")}","message":"MaaEnd Agent Service"}}\n{{"time":"{go_t("10:40:00")}","message":"in the run"}}\n{{"time":"{go_t("11:38:00")}","message":"shutdown"}}\n', at_s("11:38:12"))
        mkl("debug/mxu-tauri.log", f"{loc('09:14:23', '2026-10-10', '[%Y-%m-%d][%H:%M:%S]')} old\n{loc('10:40:00', fmt='[%Y-%m-%d][%H:%M:%S]')} in the run\n{loc('11:38:00', fmt='[%Y-%m-%d][%H:%M:%S]')} retry\n", at_s("11:38:12"))
        mkl("debug/odd.log", "no stamps at all\njust text\n", at_s("11:38:12")); mkl("debug/on_error/e.png", "png", at_s("10:50:00"))
        got_l = [n for _, n in ev.maaend_entries(rlive, lwin)]
        parts = ev.bundle_maaend(rlive, tmpdir() / "lout", "v2.28.0", lwin, datetime.fromtimestamp(at_s("11:38:15")))
        with zipfile.ZipFile(parts[0]) as z: zb = {n: z.read(n).decode("utf-8") for n in z.namelist() if n.endswith(".log")}
        gs, tr, bk1, bk0 = (zb.get(k, "") for k in ("go-service.log", "mxu-tauri.log", "maafw.bak.2026.10.12-11.10.00.000.log", "maafw.bak.2026.10.12-10.10.00.000.log"))
        check("live-log window slicing",
              (lwin[1], [n for n in got_l if n.endswith(".log")], len(parts),
               "in the run" in gs and "MaaEnd Agent Service" not in gs and "shutdown" not in gs,
               "in the run" in tr and "old" not in tr and "retry" not in tr,
               loc("11:03:00") in bk1 and loc("11:04:00") not in bk1 and loc("10:30:00") in bk1,
               loc("10:00:00") not in bk0 and loc("10:01:00") in bk0, zb.get("odd.log"), zb.get("maafw.bak.2026.10.12-10.30.00.000.log"),
               sorted(p.name for p in parts[0].parent.iterdir()), "MaaEnd Agent Service" in (dbg / "go-service.log").read_text(encoding="utf-8")),
              (at_s("11:03:09"), ["2026-10-12-3.log", "go-service.log", "maafw.bak.2026.10.12-10.10.00.000.log", "maafw.bak.2026.10.12-10.30.00.000.log",
                "maafw.bak.2026.10.12-11.10.00.000.log", "mxu-tauri.log", "odd.log", "cpp-algo/debug/maafw.log"], 1, True, True, True, True,
               "no stamps at all\njust text\n", (dbg / "maafw.bak.2026.10.12-10.30.00.000.log").read_bytes().decode("utf-8"), [parts[0].name], True))
    finally:
        if hasattr(time, "tzset"):
            os.environ.pop("TZ", None) if old_tz is None else os.environ.__setitem__("TZ", old_tz); time.tzset()

    now = datetime.now(tz=SERVER_TZ)
    with tempfile.TemporaryDirectory() as td:
        cfg_c, day = SimpleNamespace(state_dir=Path(td)), now.strftime("%Y-%m-%d")
        t_st = (now - timedelta(hours=3)).replace(microsecond=0); t_en, older = t_st + timedelta(minutes=20), t_st - timedelta(hours=5)
        led = Path(td) / f"ledger-{day}.jsonl"
        led.write_text("\n".join(json.dumps(e) for e in [
            {"run_id": f"{day}/endfield/MaaEnd-A", "script": "MaaEnd", "started": older.isoformat(), "finished": (older + timedelta(minutes=9)).isoformat(), "duration_known": True, "ok": True, "user": "u"},
            {"run_id": f"{day}/endfield/MaaEnd-B", "script": "MaaEnd", "started": t_st.isoformat(), "finished": t_en.isoformat(), "duration_known": True, "ok": True, "user": "u"},
            {"run_id": f"{day}/arknights/MAA-C", "script": "MAA", "started": t_st.isoformat(), "finished": t_en.isoformat(), "duration_known": True, "ok": True, "user": "u"}]) + "\n", encoding="utf-8")
        rid_b, w_b = cli.evidence_window(cfg_c, "MaaEnd"); rid_a, w_a = cli.evidence_window(cfg_c, "MaaEnd", run_id=f"{day}/endfield/MaaEnd-A")
        with led.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"run_id": f"{day}/endfield/MaaEnd-S", "script": "MaaEnd", "started": (now - timedelta(hours=1)).isoformat(), "finished": (now - timedelta(hours=1)).isoformat(), "duration_known": False, "ok": True, "user": "u"}) + "\n")
        rid_s, w_s = cli.evidence_window(cfg_c, "MaaEnd"); rid_h, w_h = cli.evidence_window(cfg_c, "MaaEnd", hours=2)
        since = (now - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M"); rid_si, w_si = cli.evidence_window(cfg_c, "OK-WW", since=since)
        check("CLI evidence_window",
              (rid_b, w_b, rid_a.endswith("MaaEnd-A") and w_a[0] == older.timestamp() - ev.WINDOW_SLACK,
               "没有 nope" in str(_raised(lambda: cli.evidence_window(cfg_c, "MaaEnd", run_id="nope"), SystemExit)),
               rid_s.endswith("MaaEnd-S") and abs((w_s[1] - w_s[0]) - (cli.UNKNOWN_END_SECONDS + 2 * ev.WINDOW_SLACK)) < 1,
               7190 <= w_h[1] - w_h[0] <= 7210 and rid_h.startswith("manual/MaaEnd-"),
               abs(w_si[0] - datetime.fromisoformat(since).replace(tzinfo=SERVER_TZ).timestamp()) < 1 and w_si[1] - now.timestamp() < 5,
               "--hours" in str(_raised(lambda: cli.evidence_window(cfg_c, "OK-WW"), SystemExit)),
               _raised(lambda: ev.bundle_for("MaaEnd", SimpleNamespace(maaend_dir="/x"), Path("/tmp"), None), ValueError, TypeError) is not None,
               _raised(lambda: ev.save_and_upload(SimpleNamespace(state_dir="/tmp"), "MaaEnd", "r", window=None), ValueError, TypeError) is not None),
              (f"{day}/endfield/MaaEnd-B", (t_st.timestamp() - ev.WINDOW_SLACK, t_en.timestamp() + ev.WINDOW_SLACK), True, True, True, True, True, True, True, True))

    sys.path.insert(0, str(REPO / "scripts" / "mac" / "lib")); import evidence_pull as ed
    # Real cos_get test (no mocking cos_get itself — catches nonexistent Cos.get() & SystemExit regressions)
    orig_cos_get, orig_urlopen = ed.cos_get, ed.urllib.request.urlopen
    seen_reqs = []
    class _FakeResp:
        def __init__(self, payload: bytes): self._p = payload
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self): return self._p
    def _fake_open(req, timeout=0):
        seen_reqs.append((req.full_url, req.get_header("Authorization"), timeout))
        if "missing.log" in req.full_url:
            raise ed.urllib.error.URLError("404")
        return _FakeResp(b"ok-cos-bytes")
    try:
        ed.urllib.request.urlopen = _fake_open
        cg_dir = tmpdir() / "cg"; cg_dir.mkdir(parents=True)
        creds = {"COS_SECRET_ID": "ak", "COS_SECRET_KEY": "sk", "COS_BUCKET": "b-1", "COS_REGION": "ap-shanghai"}
        ed.cos_get(creds, {"key": "daily/relay-2026-10-10.log", "name": "relay.log"}, cg_dir)
        cg_err = _raised(lambda: ed.cos_get(creds, {"key": "daily/missing.log", "name": "missing.log"}, cg_dir), Exception)
        check("evidence_pull real cos_get",
              ((cg_dir / "relay.log").read_bytes(), "q-sign-algorithm=sha1" in (seen_reqs[0][1] or ""),
               isinstance(cg_err, Exception) and not isinstance(cg_err, SystemExit)),
              (b"ok-cos-bytes", True, True))
    finally:
        ed.urllib.request.urlopen = orig_urlopen
    def pull_daily(missing):
        ed.DAILY_DEST_ROOT = tmpdir() / "daily"; ed.env = lambda _p: {"COS_SECRET_ID": "i", "COS_SECRET_KEY": "k", "COS_BUCKET": "b-1", "COS_REGION": "ap-shanghai"}
        ed.cos_get = lambda e_, u, dest: (_ for _ in ()).throw(RuntimeError("HTTP 404")) if any(u["key"].startswith(f"daily/{m}-") for m in missing) else (dest / u["name"]).write_text("10-10 01:00:00 INFO x\n", encoding="utf-8")
        sys.argv, out_io = ["evidence_pull.py", "--daily", "2026-10-10"], io.StringIO()
        with contextlib.redirect_stdout(out_io): return ed.main(), out_io.getvalue()
    try:
        rc0, _ = pull_daily([]); rc1, out1 = pull_daily(["automas-app"]); rc2, _ = pull_daily(["relay", "automas-app"])
    finally:
        ed.cos_get = orig_cos_get
    check("evidence_pull --daily", (rc0, rc1, "automas-app-2026-10-10.log：取不到" in out1, "relay-2026-10-10.log：窗口里 1 行" in out1, rc2), (0, 1, True, True, 1))


def _part_cos_upload_daily_and_concurrency():  # noqa: C901
    """COS signing/probe/list/delete, daily log upload/throttle/cap/backfill, concurrency, midnight isolation."""
    TMP = tmpdir(); os.environ.update(ARK_STATE_DIR=str(TMP / "state"), **_QUIET)
    from ark_relay.core import config as cfg_mod, engine as eng_mod, texts
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import Notifier
    from ark_relay.features import errwatch, evidence as ev

    # 1. Uploader selection, PUT/query signing, probe/fallback, list/delete, cos_diag_bucket
    maa, ALL = tmpdir() / "maa", (0.0, 4_000_000_000.0); (maa / "debug").mkdir(parents=True); (maa / "debug" / "gui.log").write_bytes(b"x" * 10)
    C0 = SimpleNamespace(state_dir=tmpdir(), cos_secret_id="", cos_secret_key="", cos_bucket="", cos_region="",
                         wecom_corpid="", wecom_secret="", wecom_agentid="", wecom_touser="@all",
                         wecom_bot_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", maaend_dir=None, maa_dir=maa, okww_dir=None, history_dir=None)
    C1 = SimpleNamespace(**{**vars(C0), "wecom_corpid": "ww1", "wecom_secret": "s", "wecom_agentid": "1000002"})
    C2 = SimpleNamespace(**{**vars(C1), "cos_secret_id": "AKID", "cos_secret_key": "SK", "cos_bucket": "ark-evidence-1250000000", "cos_region": "ap-shanghai"})
    res0 = ev.save_and_upload(C1, "MAA", "2026-09-11/arknights/MAA-17-31-00", window=ALL)
    up = ev.pick_uploader(C2, "2026-09-12/endfield/MaaEnd-10-05-40")
    auth = up.authorization("PUT", "2026-09-12_endfield_MaaEnd-10-05-40/a.zip", now=1_757_700_000)
    sig_ref = lambda key, kt, hs: hmac.new(hmac.new(key, kt.encode(), hashlib.sha1).hexdigest().encode(), f"sha1\n{kt}\n{hashlib.sha1(hs.encode()).hexdigest()}\n".encode(), hashlib.sha1).hexdigest()
    wsig = sig_ref(b"SK", "1757699940;1757703540", "put\n/2026-09-12_endfield_MaaEnd-10-05-40/a.zip\n\nhost=ark-evidence-1250000000.cos.ap-shanghai.myqcloud.com\n")
    check("COS-only uploaders & PUT signature",
          (ev.pick_uploader(C0, "x"), ev.uploaders(C1, "x"), bool(res0["archive"]), res0["uploaded"], any("没有配置 COS" in e for e in res0["errors"]),
           type(up).__name__, len(ev.uploaders(C2, "x")), up.object_key(Path("a.zip")), auth == up.authorization("PUT", "2026-09-12_endfield_MaaEnd-10-05-40/a.zip", now=1_757_700_000),
           len(auth.rsplit("=", 1)[-1]), auth.rsplit("=", 1)[-1], hasattr(ev, "WeComFiles"), hasattr(ev, "WeComBotFiles"), hasattr(ev, "Gofile"), hasattr(ev, "GOFILE")),
          (None, [], True, [], True, "Cos", 1, "2026-09-12_endfield_MaaEnd-10-05-40/a.zip", True, 40, wsig, False, False, False, False))

    ev.time.sleep = lambda s: None; opened, zf = [], tmpdir() / "MaaEnd-x.zip"; zf.write_bytes(b"z" * 1000)
    def attempt(fake, run=lambda: up.upload(zf)):
        opened.clear()
        with mock.patch.object(urllib.request, "urlopen", lambda req, timeout=0: (opened.append(req.get_method()), fake(req))[1]):
            return _raised(run, ev.PermanentUploadError, urllib.error.URLError), list(opened)
    refuse = lambda code, msg, head=None: (lambda req: head(req) if req.get_method() == "HEAD" and head else (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, code, msg, {}, None)))
    e1, op1 = attempt(refuse(451, "Unavailable"))
    e2, op2 = attempt(refuse(403, "Forbidden", head=lambda r: (_ for _ in ()).throw(urllib.error.URLError("wobble"))))
    heads, res_b = iter([urllib.error.URLError("wobble")]), []
    _, op3 = attempt(lambda req: (_ for _ in ()).throw(exc) if req.get_method() == "HEAD" and (exc := next(heads, None)) else _Resp2(b""),
                     run=lambda: res_b.append(ev.save_and_upload(C2, "MAA", "2026-11-08/arknights/MAA-09-00-00", window=ALL, uploader=up, extra=[zf])))
    e4, op4 = attempt(refuse(403, "Forbidden", head=lambda req: _Resp2(b"")))
    class _Ref:
        n = 0
        def upload(self, p): _Ref.n += 1; raise ev.PermanentUploadError("60020 ip")
    class _Flk:
        n = 0
        def upload(self, p):
            _Flk.n += 1
            if _Flk.n == 1: raise RuntimeError("500")
            return {"name": p.name, "size": 1, "store": "gofile", "page": "https://gofile.io/d/y"}
    with mock.patch.object(ev, "uploaders", lambda cfg, run_id="": [_Ref(), _Flk()]):
        res3 = ev.save_and_upload(SimpleNamespace(state_dir=tmpdir() / "state", maaend_dir=None, maa_dir=maa, okww_dir=None, history_dir=None), "MAA", "2026-09-11/arknights/MAA-17-30-00", window=ALL)
    check("COS probe 451/wobble/blip/403 & PermanentUploadError handoff",
          (isinstance(e1, ev.PermanentUploadError) and str(e1), op1, not isinstance(e2, ev.PermanentUploadError) and getattr(e2, "reason", None), op2,
           [u.get("store") for u in res_b[0]["uploaded"]], op3, ev.Cos("", "", "b", "r").probe().startswith("COS 设置不全"),
           isinstance(e4, ev.PermanentUploadError) and str(e4), op4, _Ref.n, len(res3["uploaded"]), res3.get("store"), len(res3["errors"]) == 1 and "60020" in res3["errors"][0]),
          ("COS 回了 451：腾讯云账号欠费，要充值", ["HEAD"], "wobble", ["HEAD"], ["cos"], ["HEAD", "HEAD", "PUT"], True,
           "COS 回了 403：密钥不对或没有这个桶的权限", ["HEAD", "PUT"], 1, 1, "gofile", True))

    cos_q = ev.Cos("AKIDTEST", "SKEYTEST", "ark-diag-1315873325", "ap-shanghai")
    pa = dict(p.split("=", 1) for p in cos_q.authorization("GET", "", now=1700000060, ttl=3600, params={"prefix": "cmd/", "max-keys": "100"}).split("&"))
    wsigq = sig_ref(b"SKEYTEST", "1700000000;1700003600", "get\n/\nmax-keys=100&prefix=cmd%2F\nhost=ark-diag-1315873325.cos.ap-shanghai.myqcloud.com\n")
    pages = [b'<?xml version="1.0"?><ListBucketResult xmlns="http://www.qcloud.com/document/product/436/7734"><IsTruncated>true</IsTruncated><NextMarker>cmd/2.json</NextMarker><Contents><Key>cmd/1.json</Key></Contents><Contents><Key>cmd/2.json</Key></Contents></ListBucketResult>',
             b'<?xml version="1.0"?><ListBucketResult><IsTruncated>false</IsTruncated><Contents><Key>cmd/3.json</Key></Contents></ListBucketResult>']
    reqs = []
    def fake_ld(req, timeout=None):
        reqs.append((req.get_method(), req.full_url, req.get_header("Authorization") or ""))
        if req.get_method() == "GET": return _Resp2(pages.pop(0))
        if req.full_url.endswith("missing.json"): raise urllib.error.HTTPError(req.full_url, 404, "NF", {}, io.BytesIO(b""))
        if req.full_url.endswith("denied.json"): raise urllib.error.HTTPError(req.full_url, 403, "F", {}, io.BytesIO(b""))
        return _Resp2(b"")
    with mock.patch.object(ev.urllib.request, "urlopen", fake_ld):
        keys = cos_q.list_objects("cmd/", max_keys=2, timeout=10)
        d1, d404, e403 = cos_q.delete_object("cmd/1.json"), cos_q.delete_object("cmd/missing.json"), _raised(lambda: cos_q.delete_object("cmd/denied.json"), urllib.error.HTTPError)
    for k in ("ARK_COS_DIAG_BUCKET", "COS_DIAG_BUCKET"): os.environ.pop(k, None)
    b0 = cfg_mod.Config().cos_diag_bucket
    os.environ["COS_DIAG_BUCKET"] = "custom-diag-2"; b1 = cfg_mod.Config().cos_diag_bucket
    os.environ["ARK_COS_DIAG_BUCKET"] = "custom-diag-1"; b2 = cfg_mod.Config().cos_diag_bucket
    check("Cos query-sign, list_objects, delete_object, cos_diag_bucket",
          (pa["q-header-list"], pa["q-url-param-list"], pa["q-signature"], keys,
           "prefix=cmd%2F" in reqs[0][1] and "q-url-param-list=max-keys;prefix" in reqs[0][2],
           "marker=" in reqs[1][1] and "q-url-param-list=marker;max-keys;prefix" in reqs[1][2],
           d1, reqs[2][0], reqs[2][1].endswith("/cmd/1.json") and "q-header-list=host" in reqs[2][2], d404, getattr(e403, "code", None), b0, b1, b2),
          ("host", "max-keys;prefix", wsigq, ["cmd/1.json", "cmd/2.json", "cmd/3.json"], True, True, True, "DELETE", True, True, 403, "ark-diag-1315873325", "custom-diag-2", "custom-diag-1"))

    # 2. Daily logs upload, signed_get, image-ocr, throttle, cap, errwatch, shutdown order, backfill
    class _MemCos:
        def __init__(self, held=None, sfail=None, ufail=None, signed=False):
            self.held, self.asked, self.puts, self.timeouts, self.sfail, self.ufail, self.signed = dict(held or {}), [], [], [], sfail, ufail, signed
        object_key = lambda self, p: f"daily/{p.name}"
        def size(self, key, timeout=20):
            self.asked.append(key)
            if (err := self.sfail(key) if callable(self.sfail) else self.sfail) is not None: raise err
            return len(self.held[key]) if key in self.held else None
        def upload(self, p, timeout=900):
            self.timeouts.append(timeout)
            if self.ufail is not None: raise self.ufail
            k = self.object_key(p); self.held[k] = p.read_bytes(); self.puts.append(k)
            out = {"name": p.name, "url": f"https://host/{k}", "store": "cos", "key": k}
            return dict(out, page=out["url"] + "?q-signature=abc") if self.signed else out

    def cfg_with(rlog, automas, state):
        c = Config(); c.state_dir, c.automas_dir = state, automas; c.cos_secret_id = c.cos_secret_key = c.cos_bucket = c.cos_region = "x"
        os.environ.__setitem__("ARK_LOG_FILE", str(rlog)) if rlog is not None else os.environ.pop("ARK_LOG_FILE", None); return c
    DAY = datetime.now(tz=SERVER_TZ).replace(hour=0, minute=0, second=0, microsecond=0); NOW = DAY.replace(hour=9, minute=52); RKEY = f"daily/relay-{DAY:%Y-%m-%d}.log"
    stamp = lambda d_, hh, mm, fmt="%m-%d %H:%M:%S": d_.replace(hour=hh, minute=mm).astimezone().strftime(fmt)
    wday = lambda p, d_, lns: (p.parent.mkdir(parents=True, exist_ok=True), p.write_text("".join(f"{stamp(d_, h, m)} INFO    ark.test  {tx}\n" for h, m, tx in lns), encoding="utf-8"))
    def dupload(rlog, st_, up_, *, automas=None, force=True, clk=1000.0, reset=True):
        if reset: ev._last_attempt[0] = 0.0
        return ev.upload_daily_logs(cfg_with(rlog, automas, st_), force=force, now=NOW, clock=lambda: clk, uploader=up_)

    st, rlog, am = tmpdir(), tmpdir() / "relay.log", tmpdir() / "AUTO-MAS"; wday(rlog, DAY, [(9, 0, "first"), (9, 52, "second")])
    (am / "debug").mkdir(parents=True); (am / "debug" / "app.log").write_text(f"{stamp(DAY, 9, 50, '%Y-%m-%d %H:%M:%S')} INFO first\n", encoding="utf-8")
    up1 = _MemCos(); g1 = dupload(rlog, st, up1, automas=am)
    cos_g = ev.Cos("AKID", "secret", "b-1", "ap-shanghai"); lk = cos_g.signed_get("daily/relay-x.log", ttl=60); sp = cos_g.signed_get("k").split("q-sign-time=")[1].split("&")[0].split(";")
    lk_ok = lk.split("?")[0] == "https://b-1.cos.ap-shanghai.myqcloud.com/daily/relay-x.log" and "q-signature=" in lk and cos_g.authorization("GET", "daily/relay-x.log", ttl=60) in lk
    st_ocr = tmpdir(); ocr = st_ocr / "desktop" / "image-ocr.json"; ocr.parent.mkdir(); ocr.write_text('{"a":[]}', encoding="utf-8")
    up_o = _MemCos(); ev._ocr_sent[0] = 0.0; dupload(rlog, st_ocr, up_o); dupload(rlog, st_ocr, up_o, reset=False)
    n_ocr1 = sum(k.endswith(".json") for k in up_o.puts); ocr.write_text('{"b":[]}', encoding="utf-8"); os.utime(ocr, (ev._ocr_sent[0] + 5,) * 2)
    dupload(rlog, st_ocr, up_o, reset=False); ev._ocr_sent[0] = 0.0; g_of = dupload(rlog, st_ocr, _MemCos(ufail=RuntimeError("boom")), reset=False)
    up_t = _MemCos(); dupload(rlog, st, up_t, force=False); g_th = dupload(rlog, st, up_t, force=False, clk=1005.0, reset=False); dupload(rlog, st, up_t, clk=1005.0, reset=False)
    g_ef = dupload(rlog, st, _MemCos(ufail=RuntimeError("boom"))); g_c8 = dupload(rlog, st, _MemCos(ufail=OSError("connection reset")), clk=2000.0)
    g_c8t = dupload(rlog, st, _MemCos(ufail=OSError("connection reset")), force=False, clk=2010.0, reset=False)
    big = tmpdir() / "big.log"; blns = [f"{stamp(DAY, 9, i)} INFO    ark.test  line{i}\n".encode() for i in range(10)]; big.write_bytes(b"".join(blns))
    with mock.patch.object(ev, "DAY_MAX_BYTES", 40): u40 = _MemCos(); g40 = dupload(big, st, u40)
    with mock.patch.object(ev, "DAY_MAX_BYTES", len(blns[-1])): ul = _MemCos(); gl = dupload(big, st, ul)
    check("daily upload/signed/ocr/throttle/C-08/cap",
          (sorted(k.split("/")[1] for k in up1.puts), g1["url"], b"second" in up1.held[RKEY], g1["truncated"],
           dupload(rlog, st, _MemCos(signed=True))["url"], lk_ok,
           int(sp[1]) - int(sp[0]) >= 30 * 86400, ev.Cos._content_type(Path("relay-x.log")), ev.Cos._content_type(Path("x.zip")),
           n_ocr1, sum(k.endswith(".json") for k in up_o.puts), [e for e in g_of["errors"] if "image-ocr" in e],
           g_th["skipped"], g_th["url"], set(up_t.timeouts), len(up_t.puts), g_ef["errors"], g_c8t["skipped"], g_c8t["errors"],
           g40["truncated"], b"line9" in u40.held[RKEY] and b"line0" not in u40.held[RKEY], gl["truncated"], ul.held[RKEY]),
          ([f"automas-app-{DAY:%Y-%m-%d}.log", f"relay-{DAY:%Y-%m-%d}.log"], f"https://host/{RKEY}", True, False,
           f"https://host/{RKEY}?q-signature=abc", True, True, "text/plain; charset=utf-8", "application/octet-stream",
           1, 2, [], True, f"https://host/{RKEY}", {ev.UPLOAD_TIMEOUT_S}, 2, ["relay: RuntimeError: boom"], True, g_c8["errors"], True, True, True, blns[-1]))

    def ew_push(res, msg):
        sd = tmpdir(); cap = SimpleNamespace(sent=[], send_group=lambda t, b: cap.sent.append((t, b)) or [], send=lambda t, b, **kw: cap.send_group(t, b))
        h = errwatch.ErrorKindAlert(cap, state_dir=sd, known={}, retry=(3600.0,), fallback_after=1e9); undo = _grabbing(logging.getLogger(errwatch.ARK), h)
        try: errwatch.set_evidence_uploader(lambda: res); logging.getLogger("ark.test_evidence").warning(msg); h.drain(timeout=5.0); return [b for _, b in cap.sent], sd
        finally: undo(); h.close(); errwatch.set_evidence_uploader(None)
    b_ok, _ = ew_push({"url": "https://host/daily/relay-x.log", "at": "09:52", "truncated": False, "errors": []}, "broke")
    b_no, sd_no = ew_push({"url": "", "at": "09:52", "truncated": False, "errors": ["relay: err"]}, "broke2")
    am2 = tmpdir() / "AM2"
    write_mas_yaml(am2, scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": "D:\\MAA"}}, users=[("u1", {"Info": {"Name": "arknights"}})])],
                   queues=[mas_queue("q1", {"Name": "Evening-MAA", "TimeEnabled": True, "AfterAccomplish": "NoAction"}, times=[("t1", {"Enabled": True, "Time": "21:30"})], items=[("i1", {"ScriptId": "s1"})])])
    c2 = Config(); c2.state_dir, c2.automas_dir, c2.shutdown_after_run, c2.shutdown_min_uptime = tmpdir(), am2, True, 0
    E = eng_mod.Engine(c2, source=None, state=State(c2.state_dir), notifier=Notifier(c2))
    E._scripts_running, E._idle_checkpoint, E._handled_any = (lambda: False), (lambda n=None: False), True
    E._started_at, E._boot_time = datetime(2026, 8, 21, 22, 20, tzinfo=SERVER_TZ), (lambda n: datetime(2026, 8, 21, 21, 20, tzinfo=SERVER_TZ))
    E._last_round_manual, E._unfinished_queues, E._verify_outcome, E._deferred_update_busy = (lambda n, e: False), (lambda n, e: []), (lambda r: None), (lambda: False)
    E._report_cutoff, E.state.report_sent, E._shutdown_key = (lambda n: n - timedelta(hours=1)), (lambda d: True), (lambda n: "2026-08-21")
    (E.state.dir / "ledger-2026-08-21.jsonl").write_text(json.dumps({"script": "MAA", "started": "2026-08-21T21:31:00+08:00", "finished": "2026-08-21T22:15:00+08:00", "ok": True, "run_id": "x"}) + "\n", encoding="utf-8")
    order = []; E._power_off = lambda: order.append("poweroff") or True
    with mock.patch.object(ev, "upload_daily_logs", lambda cfg, **kw: order.append("upload") or {"url": "", "at": "", "errors": []}):
        E._maybe_shutdown(datetime(2026, 8, 21, 23, 0, tzinfo=SERVER_TZ))
    check("errwatch link/failed/texts & shutdown upload order",
          (len(b_ok), "日志：https://host/daily/relay-x.log，出事时刻 " in b_ok[0], len(b_no), "日志：" in b_no[0], texts.EVIDENCE_UPLOAD_FAILED in b_no[0],
           [r for r in errwatch.day_faults(sd_no, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")) if r.get("daily_only")],
           texts.evidence_link("https://host/x.log", "09:52"), "只传了最后一部分" in texts.evidence_link("u", "09:52", True),
           texts.plain(texts.EVIDENCE_UPLOAD_FAILED), hasattr(errwatch.ErrorKindAlert, "note_daily"), order),
          (1, True, 1, False, True, [], "日志：https://host/x.log，出事时刻 09:52", True, [], False, ["upload", "poweroff"]))

    # Backfill past days
    kof = lambda d_: f"daily/relay-{d_:%Y-%m-%d}.log"
    dlns = lambda rows: "".join(f"{stamp(d_, h, m)} INFO    ark.test  {tx}\n" for d_, h, m, tx in rows).encode("utf-8")
    D1, D2, D3, D4 = (DAY - timedelta(days=n) for n in (1, 2, 3, 4)); bf_log = tmpdir() / "relay.log"
    bf_log.write_bytes(dlns(((D4, 9, 0, "d4"), (D3, 9, 0, "d3m"), (D3, 21, 40, "d3e"), (D2, 9, 0, "d2m"), (D2, 14, 7, "d2a"), (D1, 9, 0, "d1m"), (D1, 23, 59, "d1l"), (DAY, 0, 0, "tm"), (DAY, 9, 0, "td"))))
    d3_b, d2_m = dlns(((D3, 9, 0, "d3m"), (D3, 21, 40, "d3e"))), dlns(((D2, 9, 0, "d2m"),))
    bf = lambda u, log=None, **kw: ev.backfill_past_days(cfg_with(log or bf_log, None, tmpdir()), now=NOW, uploader=u, **kw)
    cos = _MemCos({kof(D3): d3_b, kof(D2): d2_m}); bef_st = (ev._last_attempt[0], dict(ev._last_ok), list(ev._last_errors))
    gbf, gbf2 = bf(cos, days=3), bf(cos, days=3); lg_c = _MemCos({kof(D1): b"x" * 5000}); bf(lg_c, days=1)
    wk_c = _MemCos({kof(D3): d3_b}); gwk = bf(wk_c); emp = tmpdir() / "emp.log"; wday(emp, DAY, [(9, 0, "td")])
    n_c = _MemCos(); gn = bf(n_c, log=emp); dn_c = _MemCos(sfail=OSError("getaddrinfo failed")); gdn = bf(dn_c)
    h500 = _MemCos(sfail=lambda k: urllib.error.HTTPError("u", 500, "x", None, None) if k == kof(D1) else None); g500 = bf(h500, days=3)
    r403 = _MemCos(ufail=ev.PermanentUploadError("COS 回了 403")); g403 = bf(r403)
    ncos = Config(); ncos.state_dir, ncos.automas_dir = tmpdir(), None; ncos.cos_secret_id = ncos.cos_secret_key = ncos.cos_bucket = ncos.cos_region = ""
    s_bf = []; ev._backfill.update(day=None, thread=None); cfg_bf = cfg_with(bf_log, None, tmpdir())
    bf_steps = [ev.backfill_step(cfg_bf, t_, start=s_bf.append) for t_ in (NOW, NOW + timedelta(hours=3), NOW + timedelta(days=1))] + [len(s_bf)]
    seen_bf = Rows(); undo_bf = _grabbing(ev._log_error_evidence, seen_bf, logging.INFO)
    with mock.patch.object(ev, "_daily_uploader", lambda c: _MemCos()): ev._run_backfill(cfg_bf, NOW)
    ok_bf = [(lv, "没有" in m and "补传上去" in m) for lv, m in seen_bf.rows]; seen_bf.rows.clear()
    with mock.patch.object(ev, "_daily_uploader", lambda c: _MemCos(sfail=OSError("getaddrinfo failed"))): ev._run_backfill(cfg_bf, NOW)
    undo_bf()
    check("backfill 7d/idempotent/errors/step/_run_backfill",
          (ev.BACKFILL_DAYS, cos.puts, gbf["kept"], gbf["errors"], [(d_, k, h) for d_, k, h, _ in gbf["sent"]],
           tuple(s in cos.held[kof(D1)] for s in (b"d1m", b"d1l", b"td", b"d2")), b"d2a" in cos.held[kof(D2)],
           kof(D4) in cos.asked, kof(DAY) in cos.asked, (ev._last_attempt[0], dict(ev._last_ok), list(ev._last_errors)),
           (gbf2["sent"], gbf2["kept"]), (lg_c.puts, len(lg_c.held[kof(D1)])), (wk_c.puts, gwk["kept"]),
           (n_c.asked, n_c.puts, gn["errors"]), (len(gdn["errors"]), len(dn_c.asked)), (len(g500["errors"]), h500.puts),
           (len(g403["errors"]), len(r403.asked)), ev.backfill_past_days(ncos, now=NOW), bf_steps, ok_bf,
           [lv for lv, _ in seen_bf.rows], "域名解析失败" in texts.relay_error_body("ark.error_evidence", seen_bf.rows[0][1], "09:52")),
          (7, [kof(D1), kof(D2)], 1, [], [(f"{D1:%Y-%m-%d}", "relay", None), (f"{D2:%Y-%m-%d}", "relay", len(d2_m))],
           (True, True, False, False), True, False, False, bef_st, ([], 3), ([], 5000), ([kof(D1), kof(D2), kof(D4)], 1),
           ([], [], []), (1, 1), (1, [kof(D2), kof(D3)]), (1, 1), {"sent": [], "kept": 0, "errors": []},
           [True, False, True, 2], [("INFO", True)] * 4, ["WARNING"], True))

    # 3. Concurrency serialization + unique temp dirs + midnight day isolation + stale .upload-* prune
    def fresh_ev(): ev._last_attempt[0], ev._last_day[0] = 0.0, ""; ev._last_ok.clear(); ev._last_errors.clear()
    d1c, d2c, d2l = datetime(2026, 11, 26, 23, 59, 30, tzinfo=SERVER_TZ), datetime(2026, 11, 27, 0, 0, 10, tzinfo=SERVER_TZ), datetime(2026, 11, 27, 0, 0, 20, tzinfo=SERVER_TZ)
    stc, rlc = tmpdir(), tmpdir() / "relay.log"
    rlc.write_text(f"{d1c.astimezone():%m-%d %H:%M:%S} INFO    ark.test  d1\n{d2c.astimezone():%m-%d %H:%M:%S} INFO    ark.test  d2\n", encoding="utf-8")
    cfg_c = cfg_with(rlc, None, stc); active, max_act, seen_p = [0], [0], []
    grd, ent, rel = threading.Lock(), threading.Event(), threading.Event()
    class _SlowUp:
        def __init__(self, gate=False): self.gate = gate
        def upload(self, p, timeout=60):
            with grd: active[0] += 1; max_act[0] = max(max_act[0], active[0]); seen_p.append(p); first = len(seen_p) == 1
            try:
                (ent.set(), rel.wait(5)) if self.gate and first else time.sleep(0.02); assert p.read_bytes()
                return {"name": p.name, "url": f"https://host/daily/{p.name}", "page": f"https://host/daily/{p.name}?sig=1"}
            finally:
                with grd: active[0] -= 1
    def pair(a_, b_):
        up_, outs_, errs_ = _SlowUp(True), [], []
        def wk(f_, tv):
            try: outs_.append(ev.upload_daily_logs(cfg_c, force=f_, now=d1c, clock=lambda: tv, uploader=up_))
            except Exception as exc: errs_.append(exc)  # noqa: BLE001
        ta, tb = threading.Thread(target=wk, args=a_), threading.Thread(target=wk, args=b_)
        ta.start(); gi = ent.wait(5); tb.start(); time.sleep(0.05); pk = max_act[0]; rel.set(); ta.join(5); tb.join(5); return gi, pk, outs_, errs_
    fresh_ev(); gi, pk, outs1, errs1 = pair((False, 1000.0), (True, 1001.0)); ddir = stc / "evidence" / "daily"
    sp_snap = ([p.name for p in seen_p], all(p.parent != ddir for p in seen_p), len({p.parent for p in seen_p}), list(ddir.iterdir()))
    fresh_ev(); seen_p.clear(); ent.clear(); rel.clear(); gi2, _, outs2, _ = pair((False, 2000.0), (False, 2002.0)); sp2_n = len(seen_p)
    fresh_ev(); u3 = _SlowUp(False)
    r_d1 = ev.upload_daily_logs(cfg_c, force=False, now=d1c, clock=lambda: 3000.0, uploader=u3)
    r_d2 = ev.upload_daily_logs(cfg_c, force=False, now=d2c, clock=lambda: 3040.0, uploader=u3)
    fresh_ev(); ev.upload_daily_logs(cfg_c, force=False, now=d1c, clock=lambda: 4000.0, uploader=u3)
    fup = SimpleNamespace(upload=lambda p, timeout=60: (_ for _ in ()).throw(OSError("cos down")))
    rf = ev.upload_daily_logs(cfg_c, force=False, now=d2c, clock=lambda: 4040.0, uploader=fup)
    rft = ev.upload_daily_logs(cfg_c, force=False, now=d2l, clock=lambda: 4050.0, uploader=fup)
    stale_t = ddir / ".upload-stale"; stale_t.mkdir(parents=True, exist_ok=True); (stale_t / "r.log").write_text("x", encoding="utf-8")
    ot = (datetime.now() - timedelta(days=40)).timestamp(); os.utime(stale_t, (ot, ot)); ev.prune(stc, 30)
    check("concurrency, dual throttle, midnight isolation, stale temp prune",
          ((gi, pk, errs1, len(outs1), max_act[0], sp_snap),
           (gi2, sp2_n, sorted(o["skipped"] for o in outs2), all("relay-2026-11-26.log" in o["url"] for o in outs2)),
           ("relay-2026-11-26.log" in r_d1["url"], r_d2["skipped"], "relay-2026-11-27.log" in r_d2["url"],
            rf["skipped"], bool(rf["errors"]), rf["url"], rft["skipped"], rft["url"], rft["truncated"], rft["errors"], stale_t.exists())),
          ((True, 1, [], 2, 1, (["relay-2026-11-26.log"] * 2, True, 2, [])), (True, 1, [False, True], True),
           (True, False, True, False, True, "", True, "", False, rf["errors"], False)))


def _part_archive_relay_and_held_evidence():  # noqa: C901
    """Stale evidence check, relay_until slicing, ledger/alarm links, bundle count, held-push dedup, self-heal red."""
    TMP = tmpdir(); am = TMP / "AUTO-MAS"; write_mas_yaml(am, scripts=[], queues=[]); (am / "debug").mkdir(); (TMP / "history").mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(TMP / "history"), ARK_AUTOMAS_DIR=str(am), ARK_STATE_DIR=str(TMP / "state"), **_QUIET)
    from ark_relay.core import engine as eng_mod, ledger as core, statestore as techlog, texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.features import errwatch, evidence, handle, outcome

    # 1. _warn_if_evidence_stale & _archive_maaend_evidence
    at = lambda *a: datetime(*a, tzinfo=SERVER_TZ)
    def run_stale(started, files, ew=None):
        d = tmpdir("stale-")
        for nm, mt in files.items(): (d / nm).write_text("x", encoding="utf-8"); os.utime(d / nm, (mt.timestamp(),) * 2)
        grab = Grab2(); undo = _grabbing(logging.getLogger(errwatch.ARK), ew if ew is not None else logging.NullHandler(), logging.INFO)
        handle.log.addHandler(grab)
        try: handle._warn_if_evidence_stale(None, SimpleNamespace(run_id="2026-10-12/endfield/MaaEnd-06-58-38", started=started), d)
        finally: undo(); handle.log.removeHandler(grab)
        return [(lv, m) for lv, m in grab.recs if lv >= logging.INFO]
    ST, ST15 = at(2026, 10, 12, 10, 59, 40), at(2026, 10, 15, 16, 34, 25)
    SH15 = {"go-service.log": at(2026, 10, 15, 16, 28, 30), "maafw.log": at(2026, 10, 15, 16, 28, 29), "automas-MaaEnd-12-34-25.log": at(2026, 10, 15, 16, 34, 26)}
    st_res = [([m for lv, m in g if lv >= logging.WARNING], any("别的轮次" in m for _, m in g) if fl else not g)
              for mt, nm, fl in ((at(2026, 10, 12, 10, 58, 9), "2026-10-12-3.log", True), (ST + timedelta(minutes=3), "2026-10-12-3.log", False),
                                 (at(2026, 10, 11, 21, 0), "2026-10-12-3.log", True), (at(2026, 10, 12, 10, 58, 9), "automas-MaaEnd-06-58-38.log", False))
              for g in [run_stale(ST, {nm: mt})]]
    g15 = run_stale(ST15, SH15); ew_qs = []
    for st_, wq in ((ST15, False), (None, True)):
        ew = errwatch.ErrorKindAlert(Refuses(), state_dir=tmpdir("ew-"), known={}, retry=(3600.0,), fallback_after=3600.0)
        try: run_stale(st_, SH15, ew); q = [str(x.get("line")) for x in ew.pending()]
        finally: ew.close()
        ew_qs.append(any("证据时间范围检查失败" in x for x in q) if wq else not q)
    rid, base, scb = "2026-10-12/endfield/MaaEnd-06-58-38", tmpdir("arch-"), []
    (base / "maaend" / "debug").mkdir(parents=True); (base / "maaend" / "debug" / "2026-10-12-3.log").write_text("x", encoding="utf-8")
    (base / "history" / "2026-10-12" / "endfield").mkdir(parents=True)
    for suf in (".log", ".json"): (base / "history" / (rid + suf)).write_text("{}", encoding="utf-8")
    handle._archive_maaend_evidence(SimpleNamespace(cfg=SimpleNamespace(maaend_dir=base / "maaend", history_dir=base / "history", state_dir=base / "state"),
                                                    _warn_if_evidence_stale=lambda r, dst: scb.append(dst)), SimpleNamespace(run_id=rid, started=ST, log_path=None))
    dst = base / "state" / "evidence" / rid.replace("/", "_")
    check("stale check & archive_maaend_evidence",
          (st_res, len([m for lv, m in g15 if lv == logging.INFO and "别的轮次" in m]), [m for lv, m in g15 if lv >= logging.WARNING],
           any("多半" in m for _, m in g15), ew_qs, sorted(p.name for p in dst.iterdir()), scb),
          ([([], True)] * 4, 2, [], False, [True, True], ["2026-10-12-3.log", "automas-MaaEnd-06-58-38.json", "automas-MaaEnd-06-58-38.log"], [dst]))

    # 2. relay_until, _hold_for_retry, _retry_healed, OK-WW/MAA incomplete, _ship_evidence 14 files
    at24 = lambda h, m, s: datetime(2026, 9, 24, h, m, s, tzinfo=SERVER_TZ)
    at24s = lambda h, m, s: at24(h, m, s).astimezone().strftime("%m-%d %H:%M:%S")
    T2 = tmpdir(); rlog = T2 / "relay.log"
    rlog.write_text(f"{at24s(9, 2, 1)} INFO ark.shutdown a\n{at24s(9, 2, 1)} INFO ark.service b\n{at24s(9, 20, 3)} INFO ark.handle held\n{at24s(9, 20, 4)} INFO ark.notify ok\n{at24s(9, 40, 0)} INFO ark.service late\n", encoding="utf-8")
    os.environ["ARK_LOG_FILE"] = str(rlog); started, finished, handled = at24(9, 3, 6).astimezone(), at24(9, 3, 8).astimezone(), at24(9, 20, 5).timestamp()
    win24 = evidence.run_window(started, finished)
    sl = lambda nm, **kw: (evidence.context_files(SimpleNamespace(automas_dir=None), win24, T2 / nm, **kw), (T2 / nm / "relay.log").read_text(encoding="utf-8"))[1]
    rl_o, rl_n, rl_c = sl("old"), sl("new", relay_until=handled), sl("cli")
    up_m = SimpleNamespace(upload=lambda p: {"name": p.name, "size": p.stat().st_size, "store": "cos", "page": "https://cos.example/MAA.zip"})
    day24 = started.astimezone(SERVER_TZ).strftime("%Y-%m-%d")
    def mk_e(d):
        e_ = SimpleNamespace(cfg=SimpleNamespace(state_dir=d, history_dir=None, automas_dir=None, maa_dir=None, maaend_dir=None, okww_dir=None),
                             state=core.State(d), notifier=Notes3(), _pending={}, persisted=[])
        e_._persist_pending = lambda: e_.persisted.append(dict(e_._pending)); return e_
    mk_r = lambda rid_, s_="MAA", ok_=False: RunRecord(run_id=rid_, script=s_, user="u", started=started, finished=finished, ok=ok_, failed_tasks=[] if ok_ else ["StartUp"], raw={"maa_result": "err"})
    with mock.patch.object(evidence, "uploaders", lambda cfg, run_id="": [up_m]), mock.patch.object(handle, "time", SimpleNamespace(time=lambda: handled)), mock.patch.object(handle, "_weekly_gates", lambda e, r: None):
        e1 = mk_e(tmpdir()); r1 = mk_r(f"{day24}/arknights/MAA-05-00-02"); e1.state.append_ledger(r1); handle._hold_for_retry(e1, r1, ("MAA", "u"))
        p_page = (e1.persisted[-1][("MAA", "u")].raw or {}).get("evidence_page")
        tech = []; ds_ = core.format_daily(day24, e1.state.read_ledger(day24), tech=tech)
        ds_s = ds_ if isinstance(ds_, str) else json.dumps(ds_, ensure_ascii=False)
        b_log = next((e1.cfg.state_dir / "evidence").glob("*/bundle/relay.log")).read_text(encoding="utf-8")
        no_al = [t for t, _, a in e1.notifier.sent if a]
        hl = Lines(); handle.log.addHandler(hl); handle.log.setLevel(logging.INFO); bn = len(e1.notifier.sent)
        handle._retry_healed(e1, mk_r(f"{day24}/arknights/MAA-05-05-00", ok_=True), ("MAA", "u")); handle.log.removeHandler(hl)
        e2 = mk_e(tmpdir()); r2 = mk_r(f"{day24}/wuwa/OK-WW-17-30-02", "OK-WW", True); e2.state.append_ledger(r2)
        e2._verify_outcome = lambda r: "OK-WW 这一轮有 1 项没干成"; handle._handle_success(e2, r2, ("OK-WW", "u"))
        al2 = [b for t, b, _ in e2.notifier.sent if t == texts.ROUND_INCOMPLETE]
        e3 = mk_e(tmpdir()); e3._already_alerted = lambda d, k: handle._already_alerted(e3, d, k); e3._mark_alerted = lambda d, k: handle._mark_alerted(e3, d, k)
        e3._unsent_unresolved, e3.SOFT_FAILS = [], {"应急理智加强剂", "自动采集"}
        r3 = mk_r(f"{day24}/arknights/MAA-17-30-02", "MAA", True); e3.state.append_ledger(r3)
        e3._verify_outcome = lambda r: outcome.verdict([outcome.Check("基建换班", False, "没换上")], "MAA"); handle._handle_success(e3, r3, ("MAA", "u"))
        p3, ent3 = [(t, b) for t, b, a in e3.notifier.sent if a], e3.state.read_ledger(day24)[0]
    cfg_s = Config(); cfg_s.state_dir, cfg_s.history_dir = tmpdir(), None
    es = eng_mod.Engine(cfg_s, source=_NoSource(), state=core.State(cfg_s.state_dir), notifier=Notes())
    with mock.patch.object(evidence, "save_and_upload", lambda *a, **k: {"files": [f"f{i}.log" for i in range(14)], "uploaded": ["u"], "page": "https://cos/p.html", "errors": []}):
        pg = handle._ship_evidence(es, RunRecord(run_id="r", script="MaaEnd", user="e", started=ST, finished=ST + timedelta(minutes=5), ok=False, failed_tasks=["x"], raw={}))
    sv = [b for t, b in es.notifier.sent if t == texts.EVIDENCE_SAVED]
    check("relay_until, hold/healed/incomplete links, 14-file count",
          ([ln[:14] for ln in rl_o.splitlines()], at24s(9, 20, 3) in rl_o, rl_n.count(at24s(9, 2, 1)), at24s(9, 20, 3) in rl_n and at24s(9, 20, 4) in rl_n, at24s(9, 40, 0) in rl_n, at24s(9, 20, 3) in rl_c,
           (e1.state.read_ledger(day24)[0].get("raw") or {}).get("evidence_page"), p_page,
           any("证据包 https://cos.example/MAA.zip" in t for t in tech), "https://cos.example/MAA.zip" in ds_s, at24s(9, 20, 3) in b_log, no_al,
           [(t, a) for t, _, a in e1.notifier.sent[bn:]], any("只进日报" in m for m in hl.lines), e1._pending,
           len(al2), "证据包：https://cos.example/MAA.zip" in al2[0], (e2.state.read_ledger(day24)[0].get("raw") or {}).get("evidence_page"),
           [t for t, _, _ in e3.notifier.sent if t == texts.ROUND_INCOMPLETE], [t for t, _ in p3], p3[0][1].splitlines()[0],
           outcome.text(ent3.get("incomplete")), (ent3.get("raw") or {}).get("evidence_page"), pg, len(sv), "里面 14 个文件" in sv[0] and "里面 1 个文件" not in sv[0]),
          ([at24s(9, 2, 1)] * 2, False, 2, True, False, False, "https://cos.example/MAA.zip", "https://cos.example/MAA.zip", True, False, True, [],
           [(texts.self_healed("MAA"), True)], False, {}, 1, True, "https://cos.example/MAA.zip", [], [texts.unresolved_undone("明日方舟", "早班")],
           "明日方舟早班跑完了但没干完：基建换班，这一类不补跑（证据包 https://cos.example/MAA.zip）",
           "MAA 这一轮有 1 项没干成，但它自己没报错：\n· 基建换班：没换上", "https://cos.example/MAA.zip", "https://cos/p.html", 1, True))

    # 3. Held push keeps evidence once + self-heal red techlog & zero recovered() AST scan
    caps = Counter(); T0 = datetime(2026, 10, 12, 6, 0, tzinfo=SERVER_TZ)
    with mock.patch.object(handle, "_archive_okww_evidence", lambda e, r: caps.update([r.run_id])), \
         mock.patch.object(handle, "_weekly_gates", lambda e, r: None), mock.patch.object(handle, "_ship_evidence", lambda e, r: ""), \
         mock.patch.object(handle, "_hand_started", lambda e, r: "t1" if r.run_id in {"OK-WW-ok", "MaaEnd-ok"} else ""):
        def bhp():
            c = Config(); c.state_dir = TMP / "state"; c.state_dir.mkdir(exist_ok=True)
            e_ = eng_mod.Engine(c, source=_NoSource(), state=core.State(c.state_dir), notifier=Notes4())
            e_._scripts_running, e_._verify_outcome, e_._archive_maaend_evidence = (lambda: False), (lambda r: None), (lambda r: caps.update([r.run_id]))
            return e_
        for scr, usr in (("OK-WW", "wuthering"), ("MaaEnd", "endfield")):
            caps.clear(); e_ = bhp(); e_._handle(RunRecord(run_id=f"{scr}-fail", script=scr, user=usr, started=T0, finished=T0 + timedelta(minutes=5), ok=False, failed_tasks=["日常任务"], raw={}))
            h1, c1 = (scr, usr) in e_._pending, caps[f"{scr}-fail"]
            e_._handle(RunRecord(run_id=f"{scr}-ok", script=scr, user=usr, started=T0 + timedelta(hours=1), finished=T0 + timedelta(hours=1, minutes=5), ok=True, failed_tasks=[], raw={}))
            c1_after = caps[f"{scr}-fail"]; caps.clear(); e2_ = bhp()
            hr = RunRecord(run_id=f"{scr}-fail2", script=scr, user=usr, started=T0, finished=T0 + timedelta(minutes=5), ok=False, failed_tasks=["日常任务"], raw={})
            e2_._handle(hr); handle._push_before_stop(e2_, hr, "06:30 停一切")
            check(f"held evidence once ({scr})", (h1, c1, (scr, usr) in e_._pending, c1_after, bool(e2_.notifier.sent), caps[f"{scr}-fail2"]), (True, 1, False, 1, True, 1))

    reds = lambda sd, dy: techlog.unhandled(techlog.path_for(dy, sd).read_text(encoding="utf-8")) if techlog.path_for(dy, sd).is_file() else []
    dr, when = TMP / "a" / "state", datetime(2026, 10, 11, 17, 50, tzinfo=SERVER_TZ)
    f1, f2 = techlog.add_red("2026-10-11", "x", ["one", "two"], state_dir=dr, now=when), techlog.add_red("2026-10-11", "y", ["three"], state_dir=dr, now=when)
    spec = importlib.util.spec_from_file_location("techlog_tool", REPO / "scripts" / "mac" / "techlog.py")
    tool = importlib.util.module_from_spec(spec); spec.loader.exec_module(tool)
    tr = techlog.path_for("2026-10-11", dr).read_text(encoding="utf-8"); tr2 = tr + "\n" + tool.handled_line("R-20261011-1750-2", "abc1234") + "\n"
    sd_ew = TMP / "b" / "state"; sd_ew.mkdir(parents=True)
    n_ew = SimpleNamespace(channels=(), sent=[], send=lambda t, b, *, alert=False, daily=False, **_kw: n_ew.sent.append((t, b)) or [])
    h_ew = errwatch.ErrorKindAlert(n_ew, state_dir=sd_ew, known={}, pace=0, retry=(0.05,))
    undo_ew = _grabbing(logging.getLogger(errwatch.ARK), h_ew, logging.INFO)
    try: lg = logging.getLogger("ark.test_evidence"); lg.warning("手机通道断了 20 秒，已重新连上"); lg.warning("这个没好"); h_ew.drain(5.0)
    finally: undo_ew(); h_ew.close()
    today_s = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    handle._self_heal_red(SimpleNamespace(cfg=SimpleNamespace(state_dir=str(TMP / "c" / "state"))), "MaaEnd 2026-10-11/endfield/MaaEnd-05-30-34 中途失败过，重试后成功", "自动采集")
    rec_hits = [f"{p.relative_to(RELAY)}:{n.lineno}" for p in sorted(RELAY.rglob("*.py")) if "tests" not in p.relative_to(RELAY).parts
                for n in _tree(p)[1] if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "recovered" and not n.args and not n.keywords]
    ews = (RELAY / "ark_relay" / "features" / "errwatch.py").read_text(encoding="utf-8")
    check("techlog red + errwatch direct push + zero recovered()",
          (f1, f2, [i for i, _ in reds(dr, "2026-10-11")], techlog.add_red("2026-10-11", "z", ["  "], state_dir=dr, now=when),
           bool(techlog.add_red("2026-10-11", "z", ["a\nb"], state_dir=TMP / "a2" / "state", now=when)) and [t for _, t in reds(TMP / "a2" / "state", "2026-10-11")] == ["a b"],
           sum(1 for ln in tr.splitlines() if tool.RED_LINE.match(ln)), [i for i, _ in techlog.unhandled(tr2)],
           len(n_ew.sent), reds(sd_ew, today_s), [("MaaEnd-05-30-34" in t, "自动采集" in t) for _, t in reds(TMP / "c" / "state", today_s)],
           rec_hits, "def note_daily" in ews, "def recovered" in ews, "RECOVERED" in ews),
          (["R-20261011-1750-1", "R-20261011-1750-2"], ["R-20261011-1750-3"], f1 + f2, [], True, 3, ["R-20261011-1750-1", "R-20261011-1750-3"],
           2, [], [(True, True)], [], False, False, False))


def _part_game_evidence():
    """Game-evidence verification: MaaEnd task_evidence/shots, daily whitelist, annihilation, OK-WW garden, B-07."""
    TMP = tmpdir(); os.environ.update(ARK_HISTORY_DIR=str(TMP / "history"), ARK_AUTOMAS_DIR="", ARK_STATE_DIR=str(TMP / "state"), **_QUIET)
    from ark_relay.core import collector, ledger as core, texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import collector_maaend, handle, outcome

    FX = fx_dir(Path(__file__), "fixtures"); FULL = (FX / "maaend_full_2026-09-01.log").read_text(encoding="utf-8")
    ev = collector_maaend.task_evidence(FULL)
    retry = ("[2026-10-05 10:41:05.000] 任务开始: 🎁赠送干员礼物\n[2026-10-05 10:41:09.000] 任务完成: 🎁赠送干员礼物\n[2026-10-05 11:00:00.000] 任务开始: 🎁赠送干员礼物\n"
             "[2026-10-05 11:00:03.000] 获得 信用 ×400\n[2026-10-05 11:00:05.000] 任务完成: 🎁赠送干员礼物\n[2026-10-05 11:01:00.000] 任务开始: 🔧装备制造\n"
             "[2026-10-05 11:01:01.000] 获得 嵌晶玉 ×25\n[2026-10-05 11:01:02.000] 任务失败: 🔧装备制造\n")
    ev2 = collector_maaend.task_evidence(retry); lp = TMP / "MaaEnd.log"; lp.write_text(FULL, encoding="utf-8")
    ROUND = ("[2026-10-05 10:41:05.000] 任务开始: 🎁赠送干员礼物\n[2026-10-05 10:42:10.000] 任务完成: 🎁赠送干员礼物\n[2026-10-05 10:42:11.000] 任务开始: 🔧装备制造\n"
             "[2026-10-05 10:43:20.000] 任务完成: 🔧装备制造\n[2026-10-05 10:43:21.000] 任务开始: 🚚转交委托\n[2026-10-05 10:44:30.000] 任务完成: 🚚转交委托\n")
    hist = TMP / "MaaEnd-06-39-48.log"; hist.write_text(ROUND, encoding="utf-8")
    STATE = TMP / "state"; rdir = STATE / "shots" / "2026-10-05" / "MaaEnd-10-41-05"; rdir.mkdir(parents=True)
    for nm, t_ in (("104105-赠送干员礼物", "10:41:08"), ("104213-赠送干员礼物", "10:42:15"), ("104322-装备制造", "10:43:25")):
        p = rdir / f"{nm}.png"; p.write_bytes(b"png"); ts = datetime.strptime(f"2026-10-05 {t_}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ).timestamp(); os.utime(p, (ts, ts))
    started = datetime(2026, 10, 5, 10, 41, 0, tzinfo=SERVER_TZ)
    rec = RunRecord(run_id="2026-10-05/endfield/MaaEnd-06-39-48", script="MaaEnd", user="endfield", started=started, finished=started + timedelta(minutes=4), ok=True, raw={"tasks_done": ["赠送干员礼物", "装备制造", "转交委托"]}, log_path=hist)
    eng = SimpleNamespace(cfg=SimpleNamespace(state_dir=STATE)); handle._mark_task_shots(eng, rec); rec.raw["tasks_evidence"] = collector_maaend.task_evidence(ROUND)
    (rdir / "104213-赠送干员礼物.png").unlink(); (rdir / "104322-装备制造.png").unlink()
    only_st = RunRecord(run_id="x", script="MaaEnd", user="endfield", started=started, finished=started + timedelta(minutes=4), ok=True, raw={}, log_path=hist); handle._mark_task_shots(eng, only_st)
    hdir = TMP / "history" / "2026-10-05" / "endfield"; hdir.mkdir(parents=True); (hdir / "MaaEnd-06-39-48.log").write_text(ROUND, encoding="utf-8")
    fresh = collector.refresh_raw({"run_id": rec.run_id, "script": "MaaEnd", "ok": True, "raw": dict(rec.raw)}, TMP / "history")
    check("MaaEnd task_evidence, shots, refresh_raw",
          (ev["赠送干员礼物"], ev["装备制造"], ev["拜访好友"], ev["基建任务"], ev["应急理智加强剂"], ev2.get("赠送干员礼物"), "装备制造" in ev2,
           collector_maaend.task_times(retry)["赠送干员礼物"], collector.parse_maaend_log(lp).get("tasks_evidence", {}).get("信用点购物"),
           rec.raw.get("tasks_shot"), core.maaend_unverified(rec.raw), only_st.raw.get("tasks_shot"), fresh["raw"].get("tasks_shot"), core.maaend_unverified(fresh["raw"])),
          ("", "", "", "获得 燎石子簇 ×1", "没有应急理智加强剂，结束任务", "获得 信用 ×400", False,
           (datetime(2026, 10, 5, 11, 0, 0), datetime(2026, 10, 5, 11, 0, 5)), "获得 折金票 ×2000",
           ["赠送干员礼物", "装备制造"], ["转交委托"], None, ["赠送干员礼物", "装备制造"], ["转交委托"]))

    ent = lambda rid, scr, h, m, dur, ok=True, **kw: {"run_id": rid, "script": scr, "user": "u", "ok": ok,
          "started": (st := datetime(2026, 10, 5, h, m, tzinfo=SERVER_TZ)).isoformat(), "finished": (st + timedelta(minutes=dur)).isoformat(),
          "duration_known": True, "transitional": False, "failed_tasks": [] if ok else ["x"], "raw": {}, "drops": {}, "recruits": {}, "sanity": None, "sanity_full_at": "", **kw}
    end = ent("2026-10-05/endfield/MaaEnd-06-39-48", "MaaEnd", 10, 41, 4, raw=fresh["raw"]); t_d, b_d = core.format_daily("2026-10-05", [end])
    all_ok = ent("2026-10-05/endfield/MaaEnd-06-39-48", "MaaEnd", 10, 41, 4, raw=dict(fresh["raw"], tasks_shot=["赠送干员礼物", "装备制造", "转交委托"]))
    old = ent("2026-10-05/endfield/MaaEnd-1", "MaaEnd", 9, 0, 4, raw={"tasks_done": ["赠送干员礼物"]})
    later = ent("2026-10-05/endfield/MaaEnd-2", "MaaEnd", 11, 0, 4, raw={"tasks_done": ["赠送干员礼物"], "tasks_evidence": {"赠送干员礼物": "获得 信用 ×400"}})
    failed = ent("2026-10-05/endfield/MaaEnd-0", "MaaEnd", 8, 0, 4, ok=False, failed_tasks=["转交委托"])
    rbare = ent("2026-10-05/endfield/MaaEnd-3", "MaaEnd", 8, 10, 2, raw={"tasks_done": ["转交委托"], "tasks_evidence": {"转交委托": ""}})
    rev = dict(rbare, raw={"tasks_done": ["转交委托"], "tasks_evidence": {"转交委托": "获得 信用 ×100"}})
    t_a, b_a = core.format_daily("2026-10-05", [ent("2026-10-05/arknights/MAA-1", "MAA", 21, 30, 20, raw={"annihilation": True, "annihilation_done": True})])
    G = "2026-09-14 10:02:11,001 INFO TaskExecutor GardenTask:Garden current: [Box(name='2000/2000')]\n"
    steps, serrs = outcome._okww_steps_split(G, 0)
    ww_t, ww_b = core.format_daily("2026-10-05", [ent("2026-10-05/wuwa/OK-WW-1", "OK-WW", 9, 0, 20, raw={"okww_steps": steps, "okww_step_errors": serrs})])
    stop = collector.parse_maaend_log(FX / "maaend_stop_task_2026-10-08.log"); stop["tasks_shot"] = ["赠送干员礼物", "装备制造"]
    base = (FX / "maaend-farm-drops" / "2026-09-28a.log").read_text(encoding="utf-8")
    tail_st = "\n[2026-09-28 11:22:40.413] 任务开始: 停止任务\n[2026-09-28 11:22:40.513] 任务完成: 停止任务\n"
    w_txt = "[2026-11-08 10:00:00.000] 任务开始: 🚚转交委托\n[2026-11-08 10:00:01.000] [WRN] x\n[2026-11-08 10:00:02.000] FailureCollector d\n[2026-11-08 10:00:03.000] 任务完成: 🚚转交委托\n"
    check("daily whitelist, annihilation, garden, 停止任务, B-07",
          ("做了 赠送干员礼物、装备制造" in b_d and core.UNVERIFIED not in b_d and "转交委托" not in b_d, t_d, core.daily_footnote([end]),
           core.format_daily("2026-10-05", [all_ok])[0], core.maaend_unverified(old["raw"]), core.day_unverified([old, later]),
           core.day_unverified([dict(old, raw=dict(old["raw"], manual_stop="09:01"))]), core.retried_notes([failed, rbare])[failed["run_id"]],
           core.retried_notes([failed, rev])[failed["run_id"]], "此前已完成" not in b_a and "没读到" not in b_a, t_a,
           "已打剿灭" in core.format_daily("2026-10-05", [ent("r2", "MAA", 21, 30, 20, raw={"annihilation": True, "sanity_spent": 25})])[1],
           core.format_daily("2026-10-05", [ent("r3", "MAA", 21, 30, 20, raw={"annihilation": True, "annihilation_progress": [1800, 1800], "annihilation_done": True})])[0],
           core.day_unverified([ent("r4", "MAA", 9, 0, 2, ok=False, failed_tasks=["f"], raw={"annihilation": True, "maa_sanity_short": {"have": 17, "cost": 25}})]),
           (steps, serrs), (ww_t, "没读到" not in ww_b), outcome._okww_steps(G + "2026-09-14 10:02:12,001 INFO TaskExecutor GardenTask:乐园任务完成, 已达到上限\n", 0),
           [c.label for c in outcome.maaend_checks(ROUND, [], own_log=False) if not c.ok and "转交委托" in c.label],
           texts.plain(core.UNVERIFIED), texts.plain("终末地 1 项没证据，不算完成 ❔"),
           "停止任务" in (stop.get("tasks_done") or []), core.maaend_unverified(stop), core.day_unverified([{"script": "MaaEnd", "ok": False, "raw": stop}]),
           "停止任务" in core._maaend_listed(stop), collector_maaend._maaend_all_done(base), collector_maaend._maaend_all_done(base.rstrip("\n") + tail_st),
           collector_maaend._maaend_all_done(base[:base.rindex("[2026-09-28 11:22:07.978]")] + tail_st),
           collector_maaend.task_evidence((FX / "maaend_stop_task_2026-10-08.log").read_text(encoding="utf-8")).get("装备制造"),
           collector_maaend.task_evidence(w_txt).get("转交委托")),
          (True, "📋 10-05 · 今日日报", "———————\n日常：1.赠送干员礼物 2.装备制造", "📋 10-05 · 全绿 ✅", ["赠送干员礼物"], [], [],
           "转交委托　后来在 08:10（东京 09:10）开始的那趟重试里程序说做完了，但没证据，不算完成", "转交委托　后来在 08:10（东京 09:10）开始的那趟重试里做成了",
           True, "📋 10-05 · 今日日报", False, "📋 10-05 · 全绿 ✅", [], ([], ["周常乐园（没读到做完，不算完成）"]), ("📋 10-05 · 今日日报", True),
           ["周常乐园（本周已完成）"], [], [], [], True, [], [], False, True, True, False, "", ""))


def _part_shots_task_and_tacet():  # noqa: C901
    """MaaEnd task-end screenshots + final alarm bundle guarantees + OK-WW tacet settlement shots."""
    from PIL import Image
    TMP = tmpdir(); AM = TMP / "AUTO-MAS"; write_mas_yaml(AM, scripts=[], queues=[]); (TMP / "history").mkdir()
    MAAEND = TMP / "maaend"; (MAAEND / "debug").mkdir(parents=True)
    os.environ.update(ARK_HISTORY_DIR=str(TMP / "history"), ARK_AUTOMAS_DIR=str(AM), ARK_MAAEND_DIR=str(MAAEND),
                      ARK_STATE_DIR=str(TMP / "state"), **_QUIET, COS_SECRET_ID="", COS_SECRET_KEY="", COS_BUCKET="", COS_REGION="")
    from ark_relay.core import engine as eng_mod, notify, texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.features import maaend_watchdog as collect_watch, evidence, handle, modes, report, task_shots

    ROUND = [("10:41:07", "10:43:33", "🎁赠送干员礼物", "GiftOperatorMain"), ("10:43:33", "10:43:53", "🔧装备制造", "GearAssemblyStart"),
             ("10:43:53", "10:45:58", "🤝拜访好友", "VisitFriendsMain"), ("10:45:59", "10:46:43", "🎁基建任务", "DijiangRewards"),
             ("10:46:43", "10:49:09", "🛍️信用点购物", "CreditShoppingMain"), ("10:49:09", "10:50:55", "🚚转交委托", "DeliveryJobsMain"),
             ("10:50:55", "10:52:16", "🛒据点交易", "OutpostTradingSchedule"), ("10:52:16", "10:52:22", "🌿环境监测", "EnvironmentMonitoringMain"),
             ("10:52:22", "10:52:43", "📦自动囤货", "AutoStockpileMain"), ("10:52:43", "10:53:07", "💰售卖弹性物资", "AutoSellMain"),
             ("10:53:08", "10:54:48", "🏪购买稳定物资", "AutoStockStapleSchedule"), ("10:54:48", "10:58:00", "⚔️协议空间", "ProtocolSpaceSchedule"),
             ("10:58:00", "11:01:54", "🗡️选剑演武", "TrialOfSwordmancyMain"), ("11:01:54", "11:28:22", "🧺自动采集", "AutoCollectSchedule"),
             ("11:28:22", "11:30:10", "📅日常奖励领取", "DailyRewardStart"), ("11:30:10", "11:30:13", "❌关闭游戏（PC）", "CloseGamePC")]
    LABELS = {e: l for _, _, l, e in ROUND}
    ev_ln = lambda dy, hms, k, ent, tid, px="7172": f"[{dy} {hms}.264][INF][Px{px}][Tx32558][Utils/EventDispatcher.hpp][L65][MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg=Tasker.Task.{k}] [details={json.dumps({'entry': ent, 'hash': '1dd55aee6e9ac409', 'task_id': tid, 'uuid': '00000000001E0236'}, separators=(',', ':'))}] "
    rlns = lambda rows=ROUND: [ev_ln("2026-10-05", hms, k, ent, 200000001 + i, px) for i, (t0, t1, _, ent) in enumerate(rows) for k, hms in (("Starting", t0), ("Succeeded", t1)) for px in ("7172", "18500")]
    class _Cam:
        def __init__(self, bad=()): self.calls, self.bad = [], set(bad)
        def __call__(self, od, nm):
            self.calls.append(nm)
            if len(self.calls) in self.bad: raise OSError("no desktop")
            od.mkdir(parents=True, exist_ok=True); p = od / f"{nm}.png"; p.write_bytes(b"\x89PNG " + nm.encode()); return p
    Cfg = SimpleNamespace(automas_dir=AM, maaend_dir=MAAEND, state_dir=TMP / "ws"); ls = lambda d: sorted(p.name for p in d.iterdir())
    rig = lambda s, bad=(), lbl=LABELS: (c := _Cam(bad), sh := task_shots.Shooter(s, lbl, c), collect_watch.Watcher(Cfg, None, sh))

    cam, sh, w = rig(Cfg.state_dir); w.feed("\n".join(rlns())); cb, qs, dr = list(cam.calls), sh.queue.qsize(), sh.drain()
    nms = ls(Cfg.state_dir / "shots" / "2026-10-05" / "MaaEnd-10-41-07")
    cam2, sh2, w2 = rig(TMP / "s2", bad={2, 3}); w2.feed("\n".join(rlns()[:12])); gr2 = Lines(); task_shots.log.addHandler(gr2); d2 = sh2.drain(); task_shots.log.removeHandler(gr2)
    _, sh3, w3 = rig(TMP / "s3"); w3.feed("\n".join(rlns()[:8])); w3.feed("\n".join(rlns([("11:35:00", "11:36:00", "🤝拜访好友", "VisitFriendsMain")]))); sh3.drain()
    sh4 = task_shots.Shooter(TMP / "s4", LABELS, _Cam()); [sh4.on_line(ln) for ln in rlns()]; sh4.drain()
    (MAAEND / "tasks").mkdir(); (MAAEND / "interface.json").write_text('{"version":"v2","import":["tasks/GiftOperator.json"]}', encoding="utf-8")
    (MAAEND / "tasks" / "GiftOperator.json").write_text('{"task":[{"name":"GiftOperator","label":"$task.GiftOperator.label","entry":"GiftOperatorMain"}]}', encoding="utf-8")
    (MAAEND / "locales" / "interface").mkdir(parents=True); (MAAEND / "locales" / "interface" / "zh_cn.json").write_text('{"task.GiftOperator.label":"🎁赠送干员礼物"}', encoding="utf-8")
    cam5 = _Cam(); sh5 = task_shots.Shooter(TMP / "s5", {}, cam5); sh5.on_line(ev_ln("2026-10-05", "10:43:33", "Succeeded", "GiftOperatorMain", 200000001)); sh5.drain()
    src_s = TMP / "agent-shot.png"; src_s.write_bytes(b"png"); mv = evidence.desktop_shot(Cfg, TMP / "out", lambda: src_s, name="104333-赠送干员礼物", move=True, quiet=True)
    st_r = TMP / "ret"
    for d_ in ("2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04", "2026-10-05"):
        (st_r / "shots" / d_ / "MaaEnd-10-00-00").mkdir(parents=True); (st_r / "shots" / d_ / "MaaEnd-10-00-00" / "x.png").write_bytes(b"x")
    (st_r / "shots" / "notes").mkdir(); (st_r / "evidence").mkdir()
    check("task_shots Shooter/relaunch/labels/desktop_shot/prune",
          (cb, qs, dr, len(nms), nms[0], nms[-1], all(f in nms for f in ("104333-赠送干员礼物.png", "104353-装备制造.png", "105055-转交委托.png", "105222-环境监测.png")),
           d2, len(cam2.calls), sum("任务截图没拿到" in m for m in gr2.lines), ls(TMP / "s2" / "shots" / "2026-10-05" / "MaaEnd-10-41-07"),
           ls(TMP / "s3" / "shots" / "2026-10-05"), ls(TMP / "s3" / "shots" / "2026-10-05" / "MaaEnd-11-35-00"), ls(TMP / "s4" / "shots" / "2026-10-05"),
           task_shots.entry_labels(MAAEND), task_shots.entry_labels(None), cam5.calls, task_shots.start(Cfg) if os.name != "nt" else None,
           mv.name, src_s.exists(), mv.read_bytes(), evidence.desktop_shot(Cfg, TMP / "out", lambda: (_ for _ in ()).throw(OSError("no")), quiet=True),
           task_shots.prune(st_r, today=date(2026, 10, 5)), ls(st_r / "shots"), (st_r / "evidence").is_dir(), task_shots.prune(TMP / "none")),
          ([], 17, 17, 17, "104107-赠送干员礼物.png", "113013-关闭游戏（PC）.png", True, 2, 4, 1, ["104107-赠送干员礼物.png", "104558-拜访好友.png"],
           ["MaaEnd-10-41-07", "MaaEnd-11-35-00"], ["113500-拜访好友.png", "113600-拜访好友.png"], ["MaaEnd-10-41-07"],
           {"GiftOperatorMain": "🎁赠送干员礼物"}, {}, ["104333-GiftOperatorMain"], None, "104333-赠送干员礼物.png", False, b"png", None,
           ["2026-10-01", "2026-10-02"], ["2026-10-03", "2026-10-04", "2026-10-05", "notes"], True, []))

    # Part B: update-restart + bare/late/OK-WW alarm evidence fallback
    class _NF:
        def __init__(self, ff=0): self.sent, self.ff = [], ff
        def send(self, t, b="", **kw):
            if kw.get("alert") and self.ff: self.ff -= 1; return ["down"]
            self.sent.append((t, b, kw.get("alert", False))); return []
    up_b = SimpleNamespace(files=[], upload=lambda p: up_b.files.append(p) or {"page": "https://cos.example/ev/MaaEnd.zip", "store": "cos"})
    at1 = lambda h, m, s=0: datetime(2026, 10, 1, h, m, s, tzinfo=SERVER_TZ)
    (MAAEND / "debug" / "2026-10-01-4.log").write_text("2026-10-01 16:11:06 INFO [App] 检测到待安装更新: v2.31.0-beta.6\n2026-10-01 16:11:06 INFO [App] 开始安装更新: a -> b\n2026-10-01 16:11:07 INFO [App] 更新安装完成\n", encoding="utf-8")
    def b_eng(nt=None):
        c = Config(); c.state_dir = tmpdir()
        e_ = eng_mod.Engine(c, source=_NoSource(), state=State(c.state_dir), notifier=nt or _NF())
        e_._scripts_running, e_._script_running, e_._verify_outcome, e_._alert_key = (lambda: False), (lambda n: False), (lambda r: None), (lambda r: handle._alert_key(e_, r))
        return e_
    fl = lambda e_: (e_._flush_pending(), [(t, b) for t, b, a in e_.notifier.sent if a])[1]
    with mock.patch.object(handle, "_weekly_gates", lambda e, r: None), mock.patch.object(evidence, "uploaders", lambda c, r: [up_b]), mock.patch.object(evidence, "context_files", lambda c, w, d, relay_until=None: []):
        eb = b_eng(); sdir = Path(eb.cfg.state_dir) / "shots" / "2026-10-01" / "MaaEnd-16-11-06"; sdir.mkdir(parents=True)
        for nm, t_ in (("161130-赠送干员礼物.png", at1(16, 11, 30)), ("090000-装备制造.png", at1(9, 0))):
            p = sdir / nm; p.write_bytes(b"\x89PNG"); os.utime(p, (t_.timestamp(),) * 2)
        handle._handle(eb, RunRecord(run_id="2026-10-01/endfield/MaaEnd-12-10-02", script="MaaEnd", user="endfield", started=at1(16, 11, 6), finished=at1(16, 11, 6), ok=False, failed_tasks=["赠送干员礼物"], raw={"maaend_result": "MaaEnd 部分任务执行失败: 🎁赠送干员礼物"}))
        hd = eb._pending.get(("MaaEnd", "endfield")); inn = zipfile.ZipFile(up_b.files[0]).namelist(); g1 = fl(eb)
        scalls, ME_RAW = [], {"maaend_result": "MaaEnd 部分任务执行失败: 🧺自动采集"}
        ship_fn = lambda pg: (lambda e_, r: (scalls.append(r.run_id), r.raw.update(evidence_page=pg) if pg else None, pg)[2])
        with mock.patch.object(handle, "_ship_evidence", ship_fn("")):
            eb2 = b_eng(_NF(1)); eb2._pending[("MaaEnd", "endfield")] = RunRecord(run_id="r1", script="MaaEnd", user="endfield", started=at1(12, 30), finished=at1(12, 40), ok=False, failed_tasks=["自动采集"], raw=dict(ME_RAW))
            eb2._flush_pending(); p_still = ("MaaEnd", "endfield") in eb2._pending; g2 = fl(eb2); sc2 = list(scalls)
        scalls.clear()
        with mock.patch.object(handle, "_ship_evidence", ship_fn("https://cos.example/late.zip")):
            eb3 = b_eng(); eb3._pending[("MaaEnd", "endfield")] = RunRecord(run_id="r2", script="MaaEnd", user="endfield", started=at1(12, 31), finished=at1(12, 40), ok=False, failed_tasks=["自动采集"], raw=dict(ME_RAW)); g3 = fl(eb3)
        scalls.clear()
        with mock.patch.object(handle, "_ship_evidence", ship_fn("")):
            eb4 = b_eng(); eb4._pending[("OK-WW", "wuwa")] = RunRecord(run_id="r3", script="OK-WW", user="wuwa", started=at1(9, 0), finished=at1(9, 30), ok=False, failed_tasks=["周本"], raw={"general_result": "周本失败"}); g4 = fl(eb4)
    check("update-restart bundle & bare/late/OK-WW alarm fallback",
          (bool(hd and hd.raw.get("maaend_update_restart")), len(up_b.files), hd.raw.get("evidence_page"),
           "161130-赠送干员礼物.png" in inn and "090000-装备制造.png" not in inn, len(g1), "https://cos.example/ev/MaaEnd.zip" in g1[0][1] and texts.EVIDENCE_NOT_SHIPPED not in g1[0][1],
           p_still, sc2, g2[0][1].count(texts.EVIDENCE_NOT_SHIPPED), "https://cos.example/late.zip" in g3[0][1] and texts.EVIDENCE_NOT_SHIPPED not in g3[0][1], len(scalls), texts.EVIDENCE_NOT_SHIPPED in g4[0][1]),
          (True, 1, "https://cos.example/ev/MaaEnd.zip", True, 1, True, True, ["r1"], 1, True, 1, True))

    # Tacet shots
    TT = tmpdir(); tshots = TT / "okww" / "data" / "apps" / "ok-ww" / "working" / "screenshots"; tshots.mkdir(parents=True)
    tstate, tcfg = TT / "state", TT / "automas" / "data" / "sid" / "Default" / "ConfigFile"; tstate.mkdir(); tcfg.mkdir(parents=True)
    (tcfg / "DailyTask.json").write_text('{"Which Tacet Suppression to Farm": 2}', encoding="utf-8")
    png = lambda p, w=1920, h=1080, noisy=False: (Image.frombytes("RGB", (w, h), os.urandom(w * h * 3)) if noisy else Image.new("RGB", (w, h), (30, 40, 50))).save(p, format="PNG")
    for fn in ("10-58-35.184_tacet_drops_original.png", "11-02-10.000_tacet_drops_original.png", "09-58-35.184_weekly_remaining_original.png"): png(tshots / fn)
    day_t = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"); LEDGER = [{"script": "OK-WW", "ok": True, "raw": {"okww_info": {"Teleport to Tacet Suppression": 3}}}]
    def mk_te(led=LEDGER):
        n = SimpleNamespace(groups=[], images=[], send=lambda t, b, **k: [], send_group=lambda t, b: n.groups.append((t, b)) or [], send_group_image=lambda p: n.images.append(Path(p).name) or [])
        return SimpleNamespace(cfg=SimpleNamespace(okww_dir=TT / "okww", automas_dir=TT / "automas"), state=SimpleNamespace(dir=tstate, read_ledger=lambda d: led), notifier=n)
    te = mk_te(); r_off = (report._attach_tacet_shots(te, day_t), list(te.notifier.groups))
    on_m, on_b = modes.set_tacet_shots(tstate, True), modes.tacet_shots_on(tstate); done1 = report._attach_tacet_shots(te, day_t)
    te2 = mk_te(); r_dup = report._attach_tacet_shots(te2, day_t); png(tshots / "12-30-00.000_tacet_drops_original.png"); r_new = report._attach_tacet_shots(te2, day_t)
    png(tshots / "13-00-00.000_tacet_drops_original.png"); te6 = mk_te(); te6.notifier.send_group = lambda t, b: (te6.notifier.groups.append((t, b)), ["down"])[1]
    r_f6 = report._attach_tacet_shots(te6, day_t); te7 = mk_te(); r_ok7 = report._attach_tacet_shots(te7, day_t); te3 = mk_te(); te3.cfg.okww_dir = None
    big_p, sml_p = TT / "big.png", TT / "sml.png"; png(big_p, noisy=True); png(sml_p, 200, 100); bout = notify._image_bytes_for_wecom(big_p)
    def cap_w(led):
        g = Grab(); report.log.addHandler(g)
        try: return report._tacet_caption(mk_te(led), day_t), g.lines
        finally: report.log.removeHandler(g)
    c_mis, w_mis = cap_w([{"ok": True, "raw": {"okww_info": {"Teleport to Tacet Suppression": 4}}}]); c_emp, w_emp = cap_w([])
    check("tacet shots full lifecycle & image resize & whitelist caption",
          (r_off, on_m, on_b, done1, te.notifier.groups[0][0], all(k in te.notifier.groups[0][1] for k in ("实际刷了第 4 个", "玄幽东岳", "羽落空尘之歌", "清邪荡煞之心", "刷完的结算页")),
           "09-58-35.184_weekly_remaining_original.png" in te.notifier.images, r_dup, r_new, r_f6, te6.notifier.images, r_ok7,
           report._attach_tacet_shots(te3, day_t), big_p.stat().st_size > notify._WECOM_IMAGE_LIMIT, len(bout) <= notify._WECOM_IMAGE_LIMIT, bout[:2],
           notify._image_bytes_for_wecom(sml_p) == sml_p.read_bytes(), "实际刷了第 5 个" in c_mis and "注意：设置里写的是" not in c_mis,
           any("实际刷取第 5 个" in m and "设置第 2 个不一致" in m for m in w_mis), "第 2 个" in c_emp and "没读到" not in c_emp,
           any("实际刷取序号未读到" in m and "第 2 个" in m for m in w_emp), modes.set_tacet_shots(tstate, False), modes.tacet_shots_on(tstate)),
          (([], []), "无音区结算截图：以后日报后面会带上", True, ["11-02-10.000_tacet_drops_original.png"], "🖼️ 无音区产出", True, False,
           [], ["12-30-00.000_tacet_drops_original.png"], [], [], ["13-00-00.000_tacet_drops_original.png"], [], True, True, b"\xff\xd8", True, True, True, True, True, "无音区结算截图：不发了", False))


def _part_scripts_running_and_concurrency():
    """AUTO-MAS v5.9 snapshot, timeout cap, _SCRIPTS_CACHE TOCTOU, and _SNAP_TIMEOUT thread safety."""
    from ark_relay.core import engine, winproc
    from ark_relay.features import maa_start_watchdog, maaend_watchdog, redbutton, runwatch

    def snap(*rows, tid="t1", qname="早班"):
        data = {f"s{i}": {"info": ({"name": n} if n else {}) | {"status": st}} for i, (n, st) in enumerate(rows)}
        return {"tasks": [{"taskId": tid, "mode": "AutoProxy", "stopping": False, "task": {"info": {"name": qname, "status": "running"},
                "scripts": {"order": [{"uid": u} for u in data], "data": data}}}]}
    V59 = snap(("MAA", "完成"), ("OK-WW", "完成"), ("MaaEnd", "运行"), tid="41453325-c293-4d0d-a6a2-779b58d52477")
    V59_DONE = snap(("MAA", "完成"), ("OK-WW", "异常"), ("MaaEnd", "完成"))
    urllib.request.urlopen = lambda *a, **k: _Resp(V59)
    check("snapshot judge, v5.9 watchdogs, redbutton",
          ([engine._judge_snapshot(s) for s in (snap(("MAA", "完成"), ("OK-WW", "异常"), ("MaaEnd", "运行")), snap(("MAA", "完成"), ("OK-WW", "等待")), snap(),
                                                snap(("MAA", "完成"), ("OK-WW", "异常")), {"tasks": []}, None, snap((None, "重试中")))],
           engine._task_items({"task_info": [{"name": "MAA", "status": "运行"}]}),
           [(i["name"], i["status"]) for i in engine._task_items(V59["tasks"][0])], engine._judge_snapshot(V59),
           [engine._script_unfinished(V59, n) for n in ("MAA", "OK-WW", "MaaEnd")], maaend_watchdog._maaend_running(V59),
           maa_start_watchdog._maa_running(V59), runwatch._queue_task(V59, "missing", "早班") is V59["tasks"][0],
           engine._judge_snapshot(V59_DONE), engine._script_unfinished(V59_DONE, "MaaEnd"), redbutton._estop_live_tasks()),
          ([True, True, True, False, False, False, True], [], [("MAA", "完成"), ("OK-WW", "完成"), ("MaaEnd", "运行")], True,
           [False, False, True], True, False, True, False, False, [("41453325-c293-4d0d-a6a2-779b58d52477", "MAA、OK-WW、MaaEnd")]))

    calls = []
    def _to(*a, **k): calls.append(1); raise TimeoutError("timed out")
    def _uto(*a, **k): calls.append(1); raise urllib.error.URLError(TimeoutError("timed out"))
    engine._SNAP_TIMEOUT.update(since=None, capped_logged=False)
    urllib.request.urlopen = _to; b1 = engine._automas_busy(); urllib.request.urlopen = _uto; b2 = engine._automas_busy()
    with mock.patch.object(engine.config, "IS_WINDOWS", True):
        calls.clear(); dum = object.__new__(engine.Engine); dum._scripts_running = lambda: (_ for _ in ()).throw(AssertionError("no fallback"))
        sr1, c1 = dum._script_running("MaaEnd"), len(calls); engine._SNAP_TIMEOUT["since"] = time.monotonic() - 240.0; fb = []
        b_cap = engine._automas_busy(); dum._scripts_running = lambda: fb.append(1) or False; sr_cap, fb_n = dum._script_running("MaaEnd"), len(fb)
        urllib.request.urlopen = lambda *a, **k: _Resp(V59); b_rec, s_clr = engine._automas_busy(), engine._SNAP_TIMEOUT["since"]
        urllib.request.urlopen = _to; b_re = engine._automas_busy()
        urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError("ref")))
        b_ref = engine._automas_busy()
    check("timeout cap, recovery, connection refused", (b1, b2, sr1, c1, b_cap, sr_cap, fb_n, b_rec, s_clr, b_re, b_ref),
          (True, True, True, 1, None, False, 1, True, None, True, None))

    # _SCRIPTS_CACHE TOCTOU + _SNAP_TIMEOUT thread safety
    def race(call, between):
        ent, rel, out, errs = threading.Event(), threading.Event(), [], []
        def wk():
            try: out.append(call())
            except BaseException as exc: errs.append(exc)  # noqa: BLE001
        def go():
            t = threading.Thread(target=wk); t.start(); r = ent.wait(5.0); between(); rel.set(); t.join(5.0); return r, out, errs
        return (lambda: (ent.set(), rel.wait(5.0))), go
    bst = {"val": False, "calls": 0}
    gate, go = race(engine.Engine._scripts_running, lambda: (bst.update(val=True), engine.forget_scripts_cache()))
    with mock.patch.object(engine.config, "IS_WINDOWS", True), mock.patch.object(engine, "_automas_busy", lambda: (bst.update(calls=bst["calls"] + 1), bst["val"])[1]), \
         mock.patch.object(engine, "_okww_up", lambda: False), mock.patch.object(winproc, "any_running", lambda n: (gate(), (winproc.ProcState.GONE, set()))[1]):
        engine.forget_scripts_cache(); r1, o1, e1 = go(); c_at1 = engine._SCRIPTS_CACHE["at"] < 0; r1_next = (engine.Engine._scripts_running(), bst["calls"])
    engine.forget_scripts_cache()
    gate2, go2 = race(lambda: object.__new__(engine.Engine)._script_running("MaaEnd"), engine.forget_scripts_cache)
    with mock.patch.object(engine.config, "IS_WINDOWS", True):
        urllib.request.urlopen = lambda *a, **k: (gate2(), (_ for _ in ()).throw(TimeoutError("t")))
        engine._SNAP_TIMEOUT.update(since=None, capped_logged=False); engine.forget_scripts_cache(); r2, o2, e2 = go2(); c_at2 = engine._SCRIPTS_CACHE["at"] < 0
    rerrs, bar = [], threading.Barrier(6)
    def ropen(url, timeout=3):
        idx = int(threading.current_thread().name.rsplit("-", 1)[-1])
        if idx % 2 == 0: raise TimeoutError("t")
        if idx == 1: raise urllib.error.URLError(ConnectionRefusedError("r"))
        return _Resp({"tasks": []})
    def rwk():
        bar.wait(5.0)
        try:
            for _ in range(40): engine._automas_snapshot()
        except BaseException as exc: rerrs.append(exc)  # noqa: BLE001
    grab = Lines(); undo = _grabbing(engine.log, grab, logging.INFO)
    urllib.request.urlopen = ropen; engine._SNAP_TIMEOUT.update(since=None, capped_logged=False)
    _threads(*[threading.Thread(target=rwk, name=f"snap-race-{i}") for i in range(6)])
    grab.lines.clear(); cbar, cerrs = threading.Barrier(6), []
    urllib.request.urlopen = lambda *a, **k: (cbar.wait(5.0), (_ for _ in ()).throw(TimeoutError("stuck")))
    def cwk():
        try: engine._automas_snapshot()
        except BaseException as exc: cerrs.append(exc)  # noqa: BLE001
    engine._SNAP_TIMEOUT.update(since=time.monotonic() - 240.0, capped_logged=False)
    _threads(*[threading.Thread(target=cwk) for _ in range(6)]); undo()
    check("TOCTOU cache & _SNAP_TIMEOUT thread safety",
          ((r1, e1, o1, c_at1, r1_next), (r2, e2, o2, c_at2), rerrs, cerrs, len([ln for ln in grab.lines if "连续超时超过" in ln])),
          ((True, [], [False], True, (True, 2)), (True, [], [True], True), [], [], 1))


def _part_self_attrs_main():  # noqa: C901
    """Every `self.x` used in the relay must actually exist."""
    if __name__ != "__main__": return
    INHERITED = {"RelayLogHandler": {"stream", "_open", "backupCount", "baseFilename", "delay", "rotate"}}
    def defined(cls):
        out = set()
        for n in ast.walk(cls):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)): out.add(n.name)
            for tgt in (n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AnnAssign, ast.For)) else []):
                for t in (tgt.elts if isinstance(n, ast.Assign) and isinstance(tgt, (ast.Tuple, ast.List)) else [tgt]):
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self": out.add(t.attr)
                    elif isinstance(t, ast.Name) and not isinstance(n, ast.For): out.add(t.id)
        return out
    used = lambda cls: {n.attr: n.lineno for n in reversed(list(ast.walk(cls)))
                        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "self" and isinstance(n.ctx, ast.Load)}
    def mod_name(f):
        ps = list(f.relative_to(RELAY).with_suffix("").parts)
        return ".".join(ps[:-1] if ps[-1] == "__init__" else ps)
    files = sorted(_relay_sources("app_main.py", "boot_stages.py"))
    if not require(f"至少扫到 20 个文件（{len(files)}）", len(files) >= 20): return
    trees = {mod_name(f): (*_tree(f), f.name == "__init__.py") for f in files}
    classes, imports = {}, {}
    for mod, (tree, nodes, is_pkg) in trees.items():
        classes[mod] = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        imps = {}
        for n in nodes:
            if isinstance(n, ast.ImportFrom):
                src = n.module or ""
                if n.level:
                    base = mod.split(".") if is_pkg else mod.split(".")[:-1]
                    src = ".".join(base[:len(base) - (n.level - 1)] + ([src] if src else []))
                for a in n.names: imps[a.asname or a.name] = (src, a.name)
        imports[mod] = imps
    def lookup(mod, name, depth=0):
        if depth > 10: return None
        if name in classes.get(mod, {}): return mod, classes[mod][name]
        src = imports.get(mod, {}).get(name)
        return lookup(src[0], src[1], depth + 1) if src else None
    def inherited(mod, cls, seen=None):
        seen, out = set() if seen is None else seen, set()
        for b in cls.bases:
            if isinstance(b, ast.Name) and (hit := lookup(mod, b.id)) and id(hit[1]) not in seen:
                seen.add(id(hit[1])); out |= defined(hit[1]) | INHERITED.get(hit[1].name, set()) | inherited(hit[0], hit[1], seen)
        return out
    problems, checked = [], 0
    for f in files:
        mod = mod_name(f)
        for cls in [n for n in trees[mod][1] if isinstance(n, ast.ClassDef)]:
            checked += 1; known = defined(cls) | INHERITED.get(cls.name, set()) | inherited(mod, cls)
            problems += [f"{f.relative_to(RELAY)}:{ln} {cls.name}.{a} 用了但没定义" for a, ln in sorted(used(cls).items()) if not a.startswith("__") and a not in known]
    check(f"self.x gate ({len(files)} files, {checked} classes)", problems, [])


def _part_undefined_names():  # noqa: C901
    """Every bare Name load across relay/ must be bound in scope or builtins."""
    if __name__ != "__main__": return
    BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__", "__spec__", "__debug__"}
    BINDERS = (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith,
               ast.ExceptHandler, ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Global, ast.Nonlocal, ast.comprehension)
    FAILED = []
    def bound_by(n):
        out = set()
        def tgt(t):
            if isinstance(t, ast.Name): out.add(t.id)
            elif isinstance(t, (ast.Tuple, ast.List)): [tgt(e) for e in t.elts]
            elif isinstance(t, ast.Starred): tgt(t.value)
        if isinstance(n, ast.Assign): [tgt(t) for t in n.targets]
        elif isinstance(n, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr, ast.For, ast.AsyncFor, ast.comprehension)): tgt(n.target)
        elif isinstance(n, (ast.With, ast.AsyncWith)): [tgt(it.optional_vars) for it in n.items if it.optional_vars is not None]
        elif isinstance(n, ast.ExceptHandler) and n.name: out.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)): out.update((a.asname or a.name).split(".")[0] for a in n.names)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)): out.add(n.name)
        elif isinstance(n, (ast.Global, ast.Nonlocal)): out.update(n.names)
        return out
    def scope_binds(sc):
        out = set()
        if isinstance(sc, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = sc.args; out.update(x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs))
            out.update(x.arg for x in (a.vararg, a.kwarg) if x is not None)
        def walk(n, top=False):
            if isinstance(n, BINDERS): out.update(bound_by(n))
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)) and not top: return
            for c in ast.iter_child_nodes(n): walk(c)
        for n in ([sc] if isinstance(sc, ast.Lambda) else list(ast.iter_child_nodes(sc))): walk(n, top=True)
        return out
    def check_scope(sc, vis, path):
        here = vis | scope_binds(sc)
        def loads(n):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)) and n is not sc:
                check_scope(n, here, path); [loads(d) for d in getattr(n, "decorator_list", [])]; return
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in here:
                FAILED.append(f"{path.relative_to(RELAY)}:{n.lineno} 读取了未定义的名字 `{n.id}`")
            for c in ast.iter_child_nodes(n): loads(c)
        for c in ast.iter_child_nodes(sc): loads(c)
    files = [f for f in _relay_sources("app_main.py", "boot_stages.py", "run.py") if f.exists()]
    if not require(f"至少扫到 20 个文件（{len(files)}）", len(files) >= 20): return
    for f in files: check_scope(_tree(f)[0], BUILTINS, f)
    check(f"bare-name scope gate ({len(files)} files)", FAILED, [])


def _part_module_table():
    """relay/README.md module table parity & split-module separation."""
    doc = (RELAY / "README.md").read_text(encoding="utf-8")
    mods = {p.stem for p in (RELAY / "ark_relay").rglob("*.py") if not ({"okww_files", "phone_parts"} & set(p.parts)) and not p.stem.startswith("_")} | {"app_main"}
    listed = set(re.findall(r"`(\w+)\.py`", doc))
    missing, extra = sorted(mods - listed), sorted(n for n in listed - mods if n not in ("run", "make-manifest") and not n.startswith("_"))
    stale = [n for n in ("shutdown", "report", "missed", "handle") if re.search(rf"engine\.py[^|\n]*{n}", doc)]
    check(f"README module table ({len(mods)} mods)", (missing, extra, stale), ([], [], []))


def _part_scripts_relay_attrs():
    """Every name scripts/windows & scripts/mac/lib read off ark_relay modules exists."""
    def missing_names(src):
        tree, alias, out = ast.parse(src), {}, []
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module == "ark_relay":
                for a in n.names: alias[a.asname or a.name] = f"ark_relay.{a.name}"
            elif isinstance(n, ast.ImportFrom) and (n.module or "").startswith("ark_relay."):
                mod = importlib.import_module(n.module)
                for a in n.names:
                    if not hasattr(mod, a.name):
                        try: importlib.import_module(f"{n.module}.{a.name}")
                        except ModuleNotFoundError: out.append(f"{n.module}.{a.name}"); continue
                    if inspect.ismodule(getattr(mod, a.name, None)): alias[a.asname or a.name] = f"{n.module}.{a.name}"
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.name.startswith("ark_relay.") and a.asname: alias[a.asname] = a.name
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in alias:
                if not hasattr(importlib.import_module(alias[n.value.id]), n.attr): out.append(f"{alias[n.value.id]}.{n.attr}")
        return out
    bad = {str(f.relative_to(REPO)): miss for d in (REPO / "scripts" / "windows", REPO / "scripts" / "mac" / "lib")
           for f in sorted(d.glob("*.py")) if (miss := missing_names(f.read_text(encoding="utf-8")))}
    check("scripts ark_relay attrs + self-tests",
          (bad, missing_names("from ark_relay.features import weeklyboss as W\nW._okww_file('x')\n"),
           missing_names("from ark_relay.features import weeklyboss as W\nW.DAILY\nW._file\nW.name_from_log\n"),
           missing_names("from ark_relay.features.weeklyboss import nope\n")),
          ({}, ["ark_relay.features.weeklyboss._okww_file"], [], ["ark_relay.features.weeklyboss.nope"]))


def _part_parts():
    """Meta-test: run_parts isolates env, monkeypatches, loggers, imports, cwd, and shared fails."""
    import _parts
    REAL, VAR, CWD, seen, later = urllib.request.urlopen, "PARTS_TEST_VARIABLE", os.getcwd(), {}, {}
    def p_dirty():
        os.environ[VAR] = "1"; urllib.request.urlopen = lambda *a, **k: None
        logging.getLogger("ark.test_evidence").propagate = False
        import colorsys; colorsys.rgb_to_hsv(0, 0, 0); os.chdir(tmpdir()); sys.exit(1)
    def p_clean():
        seen.update(env=VAR in os.environ, urlopen=urllib.request.urlopen is REAL,
                    propagate=logging.getLogger("ark.test_evidence").propagate, module="colorsys" in sys.modules, cwd=os.getcwd())
    def p_raise(): raise RuntimeError("boom")
    def p_fail(): _parts.check("1==2", 1, 2)
    def p_after(): later["fails"] = list(_parts.fails); _parts.require("ok", True)
    check("run_parts isolation", (run_parts([p_dirty, p_clean, p_raise]), seen, run_parts([p_clean]),
                                  run_parts([p_fail, p_after]), later.get("fails"), run_parts([p_after])),
          (1, {"env": False, "urlopen": True, "propagate": True, "module": False, "cwd": CWD}, 0, 1, [], 0))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_evidence_bundles_and_slicing, _part_cos_upload_daily_and_concurrency, _part_archive_relay_and_held_evidence,
        _part_game_evidence, _part_shots_task_and_tacet, _part_scripts_running_and_concurrency,
        _part_self_attrs_main, _part_undefined_names, _part_module_table, _part_scripts_relay_attrs, _part_parts,
    ]))
