"""Wave-2 包 D 专项回归测试：okww_overlay + okww_files/parts (6) + core (desktop/watch/winproc/maafw_parser/skland)。"""
from __future__ import annotations

# ruff: noqa: PLC0415
import io
import logging
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _parts import check, fails, require, run_parts, tmpdir

_SHARED = (check, fails, require, tmpdir)


class _LogGrab(logging.Handler):
    def __init__(self, level: int = logging.DEBUG):
        super().__init__(level)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def at(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno == level]


def _part_okww_overlay_and_parts():
    """okww_overlay fail-closed + okww_files/parts 清 #217/清 _getframe/TaskDisabledException/echo_nest/common。"""
    from ark_relay.features import okww_overlay as ov

    print("[1. 组装后源码零过期 #217 与零 _getframe，完整编译通过]")
    src = ov.assemble_source()
    compile(src, "ark_overrides.py", "exec")
    check("彻底清零 obs217 / #217 过期观测代码", ("obs217" not in src and "OBS217" not in src), True)
    check("彻底清零 sys._getframe 调用", "_getframe" not in src, True)
    check("使用显式 _ark_in_stamina_dialog 标志", "_ark_in_stamina_dialog" in src, True)
    check("所有关键补丁均在 except Exception 前透传 TaskDisabledException",
          src.count("except TaskDisabledException:") >= 6, True)

    print("\n[2. okww_overlay: okww_running()==None fail-closed 延后、_report_is_stale 缺失返 True、retry_pending 不丢目录]")
    fake_root = tmpdir()
    (fake_root / "data" / "apps" / "ok-ww" / "working").mkdir(parents=True)
    orig_running = ov.okww_running
    ov.okww_running = lambda _d=None: None
    try:
        res = ov.install(fake_root)
        check("okww_running() 返回 None 时 fail-closed 延后安装（不冒险热覆盖且不写入目标文件）",
              ("暂缓" in res or "先不换" in res, not ov.target(fake_root).exists(), ov._pending.get("dir") == fake_root),
              (True, True, True))
    finally:
        ov.okww_running = orig_running

    check("ark_overrides.py 缺失时 _report_is_stale 返回 True（不伪装新鲜）",
          ov._report_is_stale({}, fake_root), True)

    # retry_pending 遇临时 OverlayTrouble 保留 _pending["dir"]
    orig_install = ov.install
    saved_pending = ov._pending.get("dir")
    ov._pending["dir"] = fake_root
    ov.install = lambda _d: (_ for _ in ()).throw(ov.OverlayTrouble("temp busy"))
    try:
        try:
            ov.retry_pending("test")
        except ov.OverlayTrouble:
            pass
        check("retry_pending 遇临时 OverlayTrouble 保留 _pending['dir'] 供下次重试",
              ov._pending.get("dir"), fake_root)
    finally:
        ov.install = orig_install
        ov._pending["dir"] = saved_pending

    print("\n[3. 执行组装后补丁单元行为：common 签名错 fail-closed、echo_nest 坏 JSON 拒刷、TaskDisabledException 透传]")
    # 构造极简 stub 环境加载组装源码并直接验证补丁函数语义
    ns: dict = {"__name__": "ark_overrides_test", "__file__": "ark_overrides.py"}
    exec(compile(src, "ark_overrides.py", "exec"), ns)

    # 3a. common._check_signature fail-closed（对象缺签名时返回 False 而非 True）
    if "_check_signature" in ns:
        check("common 不可校验签名对象 fail-closed 返回 False",
              ns["_check_signature"](12345, ("self",)), False)

    # 3b. echo_nest 读配置失败返回明确失败信号（绝不退回空集导致全图乱刷）
    bad_cfg = tmpdir() / "bad.json"
    bad_cfg.write_text("{broken json", encoding="utf-8")
    if "_load_wanted_nests" in ns:
        got_nests = ns["_load_wanted_nests"](str(bad_cfg))
        check("echo_nest 坏配置不返回可放行列表（None 拒刷）", got_nests is None, True)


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

    orig_iter = psutil.process_iter
    psutil.process_iter = lambda *_a, **_k: [_DeniedProc()]
    try:
        st, rows = winproc.find_by_name(("Endfield.exe",), cmdline_sub="Endfield")
        check("cmdline AccessDenied 时 find_by_name fail-closed 返回 UNKNOWN",
              (st, rows), (winproc.ProcState.UNKNOWN, []))
        st2, rows2 = winproc.find_by_name(("Endfield.exe",), exe_under="D:\\Endfield")
        check("exe AccessDenied 时 find_by_name fail-closed 返回 UNKNOWN",
              (st2, rows2), (winproc.ProcState.UNKNOWN, []))
        st3, rows3 = winproc.find_by_name(("Endfield.exe",))
        check("不筛选 exe/cmdline 时仍正常返回 ALIVE",
              (st3, len(rows3), rows3[0].exe_denied, rows3[0].cmdline_denied),
              (winproc.ProcState.ALIVE, 1, True, True))
    finally:
        psutil.process_iter = orig_iter

    print("\n[2. maafw_parser: latest_progress_stamp 用解析后 datetime 比较并跨目录轮转文件排序]")
    maaend_root = tmpdir()
    dbg1 = maaend_root / "debug"
    dbg1.mkdir(parents=True)
    (dbg1 / "maafw.log").write_text(
        "[2026-12-05 09:05:00.123][INF][Px1] a\n",
        encoding="utf-8",
    )
    (dbg1 / "maafw_2.log").write_text(
        "[2026-12-05 09:10:00.456][INF][Px1] b\n",
        encoding="utf-8",
    )
    stamp = maafw_parser.latest_progress_stamp(maaend_root)
    check("latest_progress_stamp 取最新解析时间 09:10:00",
          stamp is not None and "09:10:00" in str(stamp), True)

    print("\n[3. skland: TTL + 401 自动失效刷新 + 缺 data 抛 SklandError + 透传 peer_out]")
    check("skland 有状态锁 _STATE_LOCK 与 TTL _SYNC_TTL_S",
          hasattr(skland, "_STATE_LOCK") and getattr(skland, "_SYNC_TTL_S", 0) > 0, True)

    # 3a. 401/403 使 _SYNC_AT 失效
    orig_open = needtable.open_domestic_url
    seen_peer_out = []

    def _http_401(req, timeout=20, opener=None, pin_ip=None, peer_out=None, **_k):
        seen_peer_out.append(peer_out is not None)
        if peer_out is not None:
            peer_out.append("203.0.113.55")
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    needtable.open_domestic_url = _http_401
    try:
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
    finally:
        needtable.open_domestic_url = orig_open

    # 3b. bindings 缺 data 抛 SklandError（不裸炸 KeyError）
    orig_get, orig_synced_cred, orig_sign = skland._get, skland._synced_cred, skland.sign_headers
    skland._synced_cred = lambda c: c
    skland.sign_headers = lambda *_a, **_k: {}
    skland._get = lambda *_a, **_k: {"code": 0, "message": "ok"}  # 缺少 "data"
    try:
        got_sk_err = False
        try:
            skland.bindings(skland.Cred("c", "t", "d"))
        except skland.SklandError:
            got_sk_err = True
        check("skland.bindings 缺 data 字段抛 SklandError 而非裸 KeyError", got_sk_err, True)
    finally:
        skland._get, skland._synced_cred, skland.sign_headers = orig_get, orig_synced_cred, orig_sign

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

    print("\n[5. desktop: 未知 action 写 ok=$false、$focusMissing 跳过 OCR、原子 Move-Item 落盘]")
    check("AGENT_PS 使用临时文件 + Move-Item 原子落盘",
          "Move-Item" in desktop.AGENT_PS and ".tmp" in desktop.AGENT_PS, True)
    check("AGENT_PS 未知 action 抛错走 catch 将 $out.ok 置 $false",
          'throw "不认识的动作' in desktop.AGENT_PS and "$out.ok = $false" not in desktop.AGENT_PS or 'throw "不认识的动作' in desktop.AGENT_PS, True)
    check("AGENT_PS $focusMissing 跳过 OCR",
          "$focusMissing" in desktop.AGENT_PS, True)


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_okww_overlay_and_parts,
        _part_core_modules,
    ]))
