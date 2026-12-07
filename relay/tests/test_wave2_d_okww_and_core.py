"""Wave-2 包 D 专项回归测试：okww_overlay + okww_files/parts (6) + core (desktop/watch/winproc/maafw_parser/skland)。"""
from __future__ import annotations

# ruff: noqa: PLC0415
import contextlib
import io
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _parts import check, run_parts, tmpdir


def _part_okww_overlay_and_parts():
    """okww_overlay fail-closed + okww_files/parts 清 #217/清 _getframe/TaskDisabledException/echo_nest/common。"""
    from ark_relay.features import okww_overlay as ov

    print("[1. 组装后源码零过期 #217 与零 _getframe，完整编译通过]")
    src = ov.assemble_source()
    compile(src, "ark_overrides.py", "exec")
    check("彻底清零 sys._getframe 调用", "_getframe" not in src, True)
    check("使用显式 _ark_in_stamina_dialog 标志", "_ark_in_stamina_dialog" in src, True)
    check("所有关键补丁均在 except Exception 前透传 TaskDisabledException",
          src.count("except TaskDisabledException:") >= 6, True)

    print("\n[2. okww_overlay: okww_running()==None fail-closed 延后、_report_is_stale 缺失返 True、retry_pending 不丢目录]")
    fake_root = tmpdir()
    (fake_root / "data" / "apps" / "ok-ww" / "working").mkdir(parents=True)
    ov.okww_running = lambda _d=None: None
    res = ov.install(fake_root)
    check("okww_running() 返回 None 时 fail-closed 延后安装（不冒险热覆盖且不写入目标文件）",
          ("暂缓" in res or "先不换" in res, not ov.target(fake_root).exists(), ov._pending.get("dir") == fake_root),
          (True, True, True))

    check("ark_overrides.py 缺失时 _report_is_stale 返回 True（不伪装新鲜）",
          ov._report_is_stale({}, fake_root), True)

    # retry_pending 遇临时 OverlayTrouble 保留 _pending["dir"]
    ov._pending["dir"] = fake_root
    ov.install = lambda _d: (_ for _ in ()).throw(ov.OverlayTrouble("temp busy"))
    with contextlib.suppress(ov.OverlayTrouble):
        ov.retry_pending("test")
    check("retry_pending 遇临时 OverlayTrouble 保留 _pending['dir'] 供下次重试",
          ov._pending.get("dir"), fake_root)

    print("\n[3. 执行组装后补丁：上游签名解析不了 fail-closed、残象聚落坏配置拒刷不退回全图乱刷]")
    ns: dict = {"__name__": "ark_overrides_test", "__file__": "ark_overrides.py"}
    exec(compile(src, "ark_overrides.py", "exec"), ns)

    # 3a. common._sig_mismatch：上游对象签名解析不了时给出拦截原因（非空即不装），不当作兼容放行
    check("common 上游签名解析不了时 fail-closed 拦下（_sig_mismatch 返回原因）",
          ns["_sig_mismatch"](12345, lambda self: None), "上游参数签名无法解析")

    # 3b. echo_nest：运行中设置没写点位、母本 NightmareNestTask.json 坏掉 → 本轮拒刷，上游 run 一次都不调
    from test_okww import _nest_class, _upstream
    cls = _nest_class(_upstream("v3.7.14-beta.2", "NightmareNestTask"))
    upstream_calls: list = []
    cls.run = lambda self: upstream_calls.append("upstream run")
    ns["_install_nest"]()
    master = tmpdir()
    (master / "NightmareNestTask.json").write_text("{broken json", encoding="utf-8")
    ptr = tmpdir() / "ark-okww-master.txt"
    ptr.write_text(str(master), encoding="utf-8")
    ns["MASTER_POINTER"] = str(ptr)
    t = object.__new__(cls)
    t.config, t._unreachable_nests, t.infos, t.errors = {}, set(), [], []
    t.log_info = lambda msg, notify=False: t.infos.append(msg)
    t.log_error = lambda msg, notify=False: t.errors.append((msg, notify))
    with contextlib.chdir(tmpdir()):                       # 没有 configs/NightmareNestTask.json 兜底
        got = cls.run(t)
    check("echo_nest 母本坏配置：本轮拒刷，上游 run 没被调用",
          (got, upstream_calls, "解析" in t._ark_only_read_err), (None, [], True))
    check("echo_nest 坏配置拒刷时进群报错（notify=True）",
          [n for m, n in t.errors if "拒绝刷残象聚落" in m], [True])


def _part_core_modules():
    """core/{winproc, maafw_parser, skland, watch, desktop} 关键根治回归。"""
    import psutil
    from ark_relay.core import desktop, maafw_parser, skland, watch, winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import needtable

    print("[1. winproc: 匹配进程名的 AccessDenied 触发 ProcState.UNKNOWN (fail-closed)]")
    class _DeniedProc:
        pid = 4321
        info = {"pid": 4321, "name": "Endfield.exe", "exe": None, "cmdline": None, "create_time": 100.0}

    psutil.process_iter = lambda *_a, **_k: [_DeniedProc()]
    for label, kw in (("cmdline AccessDenied 时 find_by_name fail-closed 返回 UNKNOWN", {"cmdline_sub": "Endfield"}),
                      ("exe AccessDenied 时 find_by_name fail-closed 返回 UNKNOWN", {"exe_under": "D:\\Endfield"})):
        check(label, tuple(winproc.find_by_name(("Endfield.exe",), **kw)), (winproc.ProcState.UNKNOWN, []))
    st3, rows3 = winproc.find_by_name(("Endfield.exe",))
    check("不筛选 exe/cmdline 时仍正常返回 ALIVE",
          (st3, len(rows3), rows3[0].exe_denied, rows3[0].cmdline_denied),
          (winproc.ProcState.ALIVE, 1, True, True))

    print("\n[2. maafw_parser: latest_progress_stamp 用解析后 datetime 比较并跨目录轮转文件排序]")
    maaend_root = tmpdir()
    dbg1 = maaend_root / "debug"
    dbg1.mkdir(parents=True)
    (dbg1 / "maafw.log").write_text("[2026-12-05 09:05:00.123][INF][Px1] a\n", encoding="utf-8")
    (dbg1 / "maafw_2.log").write_text("[2026-12-05 09:10:00.456][INF][Px1] b\n", encoding="utf-8")
    stamp = maafw_parser.latest_progress_stamp(maaend_root)
    check("latest_progress_stamp 取最新解析时间 09:10:00",
          stamp is not None and "09:10:00" in str(stamp), True)

    print("\n[3. skland: TTL + 401 自动失效刷新 + 缺 data 抛 SklandError + 透传 peer_out]")
    check("skland 有状态锁 _STATE_LOCK 与 TTL _SYNC_TTL_S",
          hasattr(skland, "_STATE_LOCK") and getattr(skland, "_SYNC_TTL_S", 0) > 0, True)

    # 3a. 401/403 使 _SYNC_AT 失效
    seen_peer_out = []

    def _http_401(req, timeout=20, opener=None, pin_ip=None, peer_out=None, **_k):
        seen_peer_out.append(peer_out is not None)
        if peer_out is not None:
            peer_out.append("203.0.113.55")
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    needtable.open_domestic_url = _http_401
    with skland._STATE_LOCK:
        skland._synced = True
        skland._synced_at = time.monotonic()
    threw_401 = False
    try:
        skland._open(urllib.request.Request("https://zonai.skland.com/api/v1/test"))
    except skland.SklandError as exc:
        threw_401 = "401" in str(exc)
    check("skland._open 透传 peer_out 给 open_domestic_url", any(seen_peer_out), True)
    check("401 响应抛出且立即清空 _synced/_synced_at 缓存",
          (threw_401, skland._synced is False and skland._synced_at == 0.0), (True, True))

    # 3a'. 公开可注入 opener：调用方 set_opener 换掉，不再改模块里的函数；换回 None 走国内 opener
    import gzip as _gz
    class _Resp(io.BytesIO):
        headers = {"Content-Encoding": "gzip"}
        def __enter__(self): return self
        def __exit__(self, *a): return False
    got_opener = []
    skland.set_opener(lambda req, *, timeout, pin_ip="", peer_out=None: (got_opener.append(timeout), _Resp(_gz.compress(b'{"code": 0}')))[1])
    try:
        via_set = skland._open(urllib.request.Request("https://zonai.skland.com/api/v1/x"))
    finally:
        skland.set_opener(None)
    seen_peer_out.clear()
    try:
        skland._open(urllib.request.Request("https://zonai.skland.com/api/v1/test"))
    except skland.SklandError:
        pass
    check("set_opener 注入的 opener 被用上（gzip 照解）、换回 None 又走国内 opener",
          (via_set, got_opener, any(seen_peer_out), callable(skland.direct_opener)), ({"code": 0}, [skland._TIMEOUT], True, True))

    # 3b. bindings 缺 data 抛 SklandError（不裸炸 KeyError）
    skland._synced_cred = lambda c: c
    skland.sign_headers = lambda *_a, **_k: {}
    skland._get = lambda *_a, **_k: {"code": 0, "message": "ok"}  # 缺少 "data"
    got_sk_err = False
    try:
        skland.bindings(skland.Cred("c", "t", "d"))
    except skland.SklandError:
        got_sk_err = True
    check("skland.bindings 缺 data 字段抛 SklandError 而非裸 KeyError", got_sk_err, True)

    print("\n[4. watch: stop_event 立即干净退出]")
    wdir = tmpdir()
    wake = threading.Event()
    stop_ev = threading.Event()
    started = watch.start(wdir, wake, stop_event=stop_ev)
    check("watch.start 启动成功", started, True)
    (wdir / "ping.txt").write_text("hi", encoding="utf-8")
    check("目录写入触发 wake 事件", wake.wait(timeout=3.0), True)
    t0 = time.monotonic()
    stop_ev.set()
    watch.stop(stop_ev, timeout=2.0)
    check("watch.stop 响应 stop_event 快速退出（< 2s）", time.monotonic() - t0 < 2.0, True)

    print("\n[5. desktop: 进程内执行器未知 action 置 ok=False、focus_missing 跳过 OCR]")
    bad_act = desktop._run_local([{"act": "unknown_op"}], None, tmpdir() / "u.png")
    check("未知 action 将 ok 置 False 并记入日志", (bad_act["ok"], any("不认识的动作" in s for s in bad_act["log"])), (False, True))
    miss_act = desktop._run_local([{"act": "ocr"}], "Games", tmpdir() / "m.png",
                                  focus_fn=lambda f: (False, None, f"focus: 没有 {f} 的窗口"))
    check("focus_missing 跳过 OCR 且返回 focus_missing=True",
          (miss_act["ok"], miss_act.get("focus_missing"), "skip ocr: focus missing" in miss_act["log"]), (True, True, True))


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_okww_overlay_and_parts,
        _part_core_modules,
    ]))
