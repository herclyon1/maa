"""SQLite WAL 统一状态引擎、ShutdownFSM 16 级优先级真值撞击、runwatch 停滞检测、跨年 ISO-8601 与证据目录轮转实测。"""
from __future__ import annotations

# ruff: noqa: PLC0415
import contextlib
import importlib.util
import io
import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
import time
import types
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, require, run_parts, tmpdir

_SHARED = (check, fails, fx_dir, require, tmpdir)
_RELAY = Path(__file__).resolve().parents[1]
_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_RELAY))


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, _REPO / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _part_wal_concurrency_and_migration():
    """① SQLite WAL PRAGMA 实证 ＋ 12 线程高并发读写零 WinError 32/零丢失 ＋ 旧 state.json 平滑迁移与备份。"""
    from ark_relay.core import statestore
    from ark_relay.core.statestore import StateStore

    print("[1. 旧 state.json 首次启动自动平滑迁入 state.db，保留原备份不丢旧数据]")
    d_mig = tmpdir("wal-mig-")
    legacy_payload = {
        "marks": {"report:2026-11-28": "2026-11-28T22:00:00", "alerted:2026-11-28": ["k1", "k2"]},
        "modes": {"debug_until": "2026-11-29 08:30", "skip_next_shutdown": True},
        "weekly": {"garden": {"done_week": "2026-W48"}, "boss": {"index": 2, "name": "角", "done_week": "2026-W48"}},
        "versions": {"code": "20261128010000", "okww": "v3.9.1"},
        "updates": {"preupdate": {"day": "2026-11-28", "at": "2026-11-28T08:46:00+08:00", "clean": True}},
        "queues": {"phone_seen": ["m1", "m2"], "inbox_version": "42"},
    }
    raw_orig = json.dumps(legacy_payload, ensure_ascii=False, indent=2)
    (d_mig / statestore.FILE).write_text(raw_orig, encoding="utf-8")

    st = StateStore(d_mig)
    check("自动生成了 state.db", (d_mig / statestore.DB_FILE).is_file(), True)
    bak = d_mig / statestore.JSON_BACKUP_FILE
    check("保留了迁移前原 state.json 备份且逐字节一致", bak.is_file() and bak.read_text(encoding="utf-8") == raw_orig, True)
    for sec, kv in legacy_payload.items():
        check(f"迁移后 {sec} 分区完整一致", st.section(sec), kv)

    # 验证真实 SQLite WAL PRAGMA 与 meta 迁移记录
    conn = sqlite3.connect(str(d_mig / statestore.DB_FILE))
    try:
        jmode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
        meta_rows = dict(conn.execute("SELECT k, v FROM meta").fetchall())
    finally:
        conn.close()
    check("state.db 持久化 journal_mode 为 wal", jmode, "wal")
    check("meta 记录了 migrated_from_json 与 schema_version",
          ("migrated_from_json" in meta_rows, meta_rows.get("schema_version")), (True, "1"))

    # 校验 _open_conn 的运行时 PRAGMA（WAL + busy_timeout=5000 + synchronous=FULL(2)）
    c2 = statestore._open_conn(d_mig / statestore.DB_FILE, init=False)
    try:
        jm = c2.execute("PRAGMA journal_mode").fetchone()[0].lower()
        bt = c2.execute("PRAGMA busy_timeout").fetchone()[0]
        sy = c2.execute("PRAGMA synchronous").fetchone()[0]
    finally:
        c2.close()
    check("运行时 PRAGMA 锁定 journal_mode=wal / busy_timeout=5000 / synchronous=FULL(2)",
          (jm, bt, sy), ("wal", 5000, 2))

    print("\n[2. 12 线程高并发混合读写（含模拟杀软锁 state.json 触发 WinError 32）：零异常、零丢键]")
    d_conc = tmpdir("wal-conc-")
    StateStore(d_conc).set("marks", "alerted:2026-11-28", [])

    real_atomic_write = statestore.atomic_write_text

    def av_locked_json(path, text):
        # 模拟 Windows 杀软随机锁住兼容快照 state.json（WinError 32），验证主库 WAL 写盘完全不受影响
        if Path(path).name == statestore.FILE:
            exc = PermissionError(13, "The process cannot access the file because it is being used")
            exc.winerror = 32
            raise exc
        return real_atomic_write(path, text)

    errors: list[str] = []
    n_threads = 12
    n_iters = 25
    barrier = threading.Barrier(n_threads)

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5)
            for i in range(n_iters):
                s = StateStore(d_conc)
                tag = f"t{tid:02d}-{i:02d}"
                s.update("marks", "alerted:2026-11-28", lambda cur, tg=tag: [*(cur or []), tg])
                if i % 5 == 0:
                    s.set("marks", f"banner:pool-{tid}-{i}", True)
                if i % 7 == 0:
                    s.atomic("queues", lambda sec, tg=tag: sec.__setitem__("phone_seen", [*(sec.get("phone_seen") or []), tg]))
                _ = s.get("marks", "alerted:2026-11-28")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"T{tid}: {type(exc).__name__}: {exc}")

    statestore.atomic_write_text = av_locked_json
    try:
        threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(n_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)
    finally:
        statestore.atomic_write_text = real_atomic_write

    check("12 线程并发 + state.json WinError 32 锁干扰下零异常", errors, [])
    final_store = StateStore(d_conc)
    marks_got = final_store.get("marks", "alerted:2026-11-28") or []
    check("alerted 列表精确保存全部 300 次更新（零覆盖丢失）", len(marks_got), n_threads * n_iters)
    check("全部 300 个唯一标识均在库中", len(set(marks_got)), n_threads * n_iters)
    banners = [k for k in final_store.section("marks") if k.startswith("banner:pool-")]
    check("并发 set 的 60 个 banner 键零丢失", len(banners), n_threads * (n_iters // 5))
    seen_list = final_store.get("queues", "phone_seen") or []
    expected_seen = n_threads * len([i for i in range(n_iters) if i % 7 == 0])
    check("并发 atomic 写入的 phone_seen 零丢失", len(seen_list), expected_seen)

    print("\n[3. D-31 回退旧版再升级：较新 state.json 安全合并迁入 state.db（保留备份，并集去重记号，自写快照不误重迁）]")
    d_rb = tmpdir("wal-rollback-")
    s_rb = StateStore(d_rb)
    s_rb.set("queues", "phone_seen", ["m1", "m2"])
    s_rb.set("marks", "alerted:2026-11-28", ["k-db-only", "k-shared"])
    s_rb.set("modes", "debug_until", "2026-11-29 08:30")
    s_rb.set("versions", "code", "20261129010000")
    # 模拟正常重启（state.json 是本版刚导出的镜像，即使 mtime 略晚也不应触发重迁）
    json_p = d_rb / statestore.FILE
    db_p = d_rb / statestore.DB_FILE
    future_ts = time.time() + 10.0
    os.utime(json_p, (future_ts, future_ts))
    statestore._SWEPT.discard(str(d_rb))
    _ = StateStore(d_rb)
    check("本版自写兼容快照 mtime 较新时不触发误重迁（0 份 reimport 备份）",
          list(d_rb.glob("*.pre-reimport-*.bak")), [])
    # 模拟回退到旧版中继：旧版修改 state.json（新增 m3 / k-rollback，撤掉 debug_until，写入新版本）
    rb_payload = json.loads(json_p.read_text(encoding="utf-8"))
    rb_payload["queues"]["phone_seen"] = ["m1", "m3"]
    rb_payload["marks"]["alerted:2026-11-28"] = ["k-shared", "k-rollback"]
    rb_payload["modes"].pop("debug_until", None)
    rb_payload["versions"]["code"] = "20261128090000"
    json_p.write_text(json.dumps(rb_payload, ensure_ascii=False, indent=1), encoding="utf-8")
    rb_ts = max(db_p.stat().st_mtime, time.time()) + 20.0
    os.utime(json_p, (rb_ts, rb_ts))
    statestore._SWEPT.discard(str(d_rb))
    statestore._LAST_GOOD.pop(str(db_p), None)
    s_up = StateStore(d_rb)
    check("回退再升级：phone_seen 取并集保留双边消息不丢失不重放",
          s_up.get("queues", "phone_seen"), ["m1", "m2", "m3"])
    check("回退再升级：alerted:* 取并集保留双边告警记号",
          s_up.get("marks", "alerted:2026-11-28"), ["k-db-only", "k-shared", "k-rollback"])
    check("回退再升级：采纳旧版期间的删除与更新（debug_until 已撤、versions.code 更新）",
          (s_up.get("modes", "debug_until"), s_up.get("versions", "code")),
          (None, "20261128090000"))
    check("回退再升级：同时留存 state.db 与 state.json 重迁备份",
          (bool(list(d_rb.glob("state.db.pre-reimport-*.bak"))),
           bool(list(d_rb.glob("state.json.reimport-*.bak")))),
          (True, True))

    print("\n[4. StateStore(read_only=True)：供 smoke.py 纯只读巡检，零建库、零迁移、零改盘]")
    d_ro_json = tmpdir("ro-json-")
    (d_ro_json / statestore.FILE).write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")
    (d_ro_json / "state.json.stray.tmp").write_text("old", encoding="utf-8")
    os.utime(d_ro_json / "state.json.stray.tmp", (1_700_000_000, 1_700_000_000))
    before_files = sorted(p.name for p in d_ro_json.iterdir())
    s_ro = StateStore(d_ro_json, read_only=True)
    check("read_only=True 可读全部 6 分区旧 state.json",
          (s_ro.section("weekly"), s_ro.get("versions", "code")),
          (legacy_payload["weekly"], "20261128010000"))
    check("read_only=True 零写盘（不建 state.db、不建 .bak、不清残留文件）",
          sorted(p.name for p in d_ro_json.iterdir()), before_files)
    ro_refused = False
    try:
        s_ro.set("versions", "code", "999")
    except PermissionError:
        ro_refused = True
    check("read_only=True 拒绝写操作", ro_refused, True)
    # 同样验证已迁移到 state.db 的目录用 read_only=True 纯只读打开成功且拒写
    s_ro_db = StateStore(d_rb, read_only=True)
    check("read_only=True 纯只读打开 state.db 正常读出全部段",
          s_ro_db.get("queues", "phone_seen"), ["m1", "m2", "m3"])


def _part_fail_closed_corruption():
    """② 损坏状态文件/回执/忙闲记录读失败一律 fail-closed 显式报错，绝不按空覆写清盘；原子写核验。"""
    from ark_relay import __main__ as cli_main
    from ark_relay.core import engine as engine_mod
    from ark_relay.core import statestore
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.statestore import StateCorruptError, StateStore
    from ark_relay.features import modes, shutdown
    import app_main
    import pkg_layout

    err_logs: list[tuple[str, str]] = []

    class _ErrCap(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                err_logs.append((record.name, record.getMessage()))

    cap = _ErrCap()
    for lg_name in ("ark.statestore", "ark.modes", "ark.shutdown", "ark.engine"):
        logging.getLogger(lg_name).addHandler(cap)

    try:
        print("[1. 损坏 state.db（乱码 / 0 字节截断 / 坏 JSON 行）：读写均抛 StateCorruptError，绝不覆写清盘]")
        d1 = tmpdir("corrupt-db-garbage-")
        s1 = StateStore(d1)
        s1.set("modes", "debug_until", "2026-11-30 08:30")
        garbage = b"NOT-A-SQLITE-FILE-\x00\xff\xfe-CORRUPTED"
        (d1 / statestore.DB_FILE).write_bytes(garbage)
        statestore._DB_INITIALIZED.discard(str(d1 / statestore.DB_FILE))
        err_logs.clear()

        read_err = write_err = ""
        try:
            StateStore(d1).get("modes", "debug_until")
        except StateCorruptError as exc:
            read_err = type(exc).__name__
        try:
            StateStore(d1).set("versions", "okww", "v9.9")
        except StateCorruptError as exc:
            write_err = type(exc).__name__
        check("乱码 state.db 读写均 fail-closed 抛 StateCorruptError", (read_err, write_err),
              ("StateCorruptError", "StateCorruptError"))
        check("乱码 state.db 字节原样留存（绝不覆写清盘）", (d1 / statestore.DB_FILE).read_bytes(), garbage)
        check("乱码 state.db 已另存 .corrupt-* 备份", len(list(d1.glob("state.db.corrupt-*"))), 1)
        check("明确记录了 ark.statestore ERROR 日志", any(n == "ark.statestore" for n, _ in err_logs), True)

        # 0 字节截断 state.db
        d_zero = tmpdir("corrupt-db-zero-")
        (d_zero / statestore.DB_FILE).write_bytes(b"")
        zero_err = ""
        try:
            StateStore(d_zero).set("versions", "okww", "v1")
        except StateCorruptError as exc:
            zero_err = type(exc).__name__
        check("0 字节截断 state.db 写操作 fail-closed 拒绝清盘",
              (zero_err, (d_zero / statestore.DB_FILE).stat().st_size), ("StateCorruptError", 0))

        # kv 表内单行 value JSON 损坏
        d_badrow = tmpdir("corrupt-db-row-")
        StateStore(d_badrow).set("versions", "code", "20261128")
        conn = sqlite3.connect(str(d_badrow / statestore.DB_FILE))
        conn.execute("UPDATE kv SET value = '{broken-json' WHERE section='versions' AND key='code'")
        conn.commit()
        conn.close()
        row_err = ""
        try:
            StateStore(d_badrow).get("versions", "code")
        except StateCorruptError as exc:
            row_err = type(exc).__name__
        check("kv 行 JSON 损坏同样 fail-closed 抛 StateCorruptError", row_err, "StateCorruptError")

        print("\n[2. modes.add_receipt / receipts 读失败绝不静默返 [] 覆写丢旧回执；set_tacet_shots 原子写]")
        d_rcpt = tmpdir("corrupt-rcpt-")
        rcpt_file = d_rcpt / modes._RECEIPTS
        broken_rcpt = '[{"action":"old","ok":true'
        rcpt_file.write_text(broken_rcpt, encoding="utf-8")
        err_logs.clear()
        r_raised = a_raised = False
        try:
            modes.receipts(d_rcpt)
        except ValueError:
            r_raised = True
        try:
            modes.add_receipt(d_rcpt, "new_act", True, "新回执")
        except ValueError:
            a_raised = True
        check("损坏 phone-receipts.json：receipts 与 add_receipt 均显式报错", (r_raised, a_raised), (True, True))
        check("损坏 phone-receipts.json 未被覆写清空", rcpt_file.read_text(encoding="utf-8"), broken_rcpt)
        check("记录了 ark.modes ERROR 日志", any(n == "ark.modes" for n, _ in err_logs), True)

        # tacet-shots.on 原子写验证
        d_tacet = tmpdir("tacet-atomic-")
        check("set_tacet_shots(True) 写入生效", (modes.set_tacet_shots(d_tacet, True).startswith("无音区"), modes.tacet_shots_on(d_tacet)),
              (True, True))
        modes.set_tacet_shots(d_tacet, False)
        check("set_tacet_shots(False) 清除生效", modes.tacet_shots_on(d_tacet), False)

        print("\n[3. engine._note_other_modes_in 与 shutdown._forfeited / relay_poweroff_recorded 读失败 fail-closed]")
        d_busy = tmpdir("corrupt-busy-")
        busy_file = d_busy / engine_mod.BUSY_FILE
        broken_busy = "{broken-busy"
        busy_file.write_text(broken_busy, encoding="utf-8")
        err_logs.clear()
        snap_other = {"tasks": [{"taskId": "t-cfg", "mode": "ScriptConfig", "task_info": [{"name": "MaaEnd", "status": "运行"}]}]}
        now = datetime(2026, 11, 28, 22, 0, tzinfo=SERVER_TZ)
        engine_mod._note_other_modes_in(d_busy, None, snap_other, True, now)
        check("损坏 machinecheck-busy.json 未被按空覆写清盘", busy_file.read_text(encoding="utf-8"), broken_busy)
        check("记录了 ark.engine ERROR 日志", any(n == "ark.engine" for n, _ in err_logs), True)

        # shutdown._forfeited & relay_poweroff_recorded 读失败均打 ERROR 且 fail-closed
        err_logs.clear()
        broken_eng = types.SimpleNamespace(
            state=types.SimpleNamespace(store=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(StateCorruptError("boom")))),
        )
        forfeit_why = shutdown._forfeited(broken_eng, [{"name": "晚班", "due": now}])
        check("_forfeited 读失败 fail-closed 返回非空阻断原因（禁止误关机）", bool(forfeit_why), True)
        check("relay_poweroff_recorded 在损坏 state.db 上返回 False 且记录 ERROR",
              (shutdown.relay_poweroff_recorded(d1, now), any(n == "ark.shutdown" for n, _ in err_logs)),
              (False, True))
        check("modes.debug_active 在损坏 state.db 上 fail-closed 返回 True", modes.debug_active(d1, now), True)
        check("modes.alarm_hold_info 在损坏 state.db 上 fail-closed 返回 corrupt 锁",
              bool((modes.alarm_hold_info(d1, now) or {}).get("corrupt")), True)

        print("\n[4. pkg_layout._write_whole 并发不撞 .tmp 名 ＋ app_main / __main__ 原子写]")
        d_pkg = tmpdir("pkg-atomic-")
        target = d_pkg / "current.txt"
        pkg_errs: list[str] = []

        def pkg_worker(idx: int) -> None:
            try:
                for j in range(30):
                    pkg_layout._write_whole(target, f"20261128-{idx}-{j}\n")
            except Exception as exc:  # noqa: BLE001
                pkg_errs.append(f"{type(exc).__name__}: {exc}")

        pths = [threading.Thread(target=pkg_worker, args=(i,)) for i in range(6)]
        for th in pths:
            th.start()
        for th in pths:
            th.join(timeout=15)
        check("pkg_layout._write_whole 6 线程并发无 .tmp 撞名报错", pkg_errs, [])
        check("pkg_layout._write_whole 写完无残留 .tmp 文件", list(d_pkg.glob("*.tmp")), [])

        d_app = tmpdir("app-atomic-")
        orig_data = app_main.DATA
        try:
            app_main.DATA = d_app
            app_main._mark_session_ending()
            app_main._record_crash("RuntimeError: test-crash", data=d_app)
        finally:
            app_main.DATA = orig_data
        check("session-ending.txt 原子落盘且含完整年份时间戳",
              (d_app / app_main.SESSION_ENDING).read_text(encoding="utf-8").startswith("20"), True)
        check("start-error.txt 原子落盘且含崩溃信息",
              "RuntimeError: test-crash" in (d_app / app_main.START_ERROR).read_text(encoding="utf-8"), True)

        # 4b. preupdate.should_run 遇损坏 state.db：记录 ERROR、保留 .corrupt-* 且不覆写清盘，同时返回 True 不静默禁用预更新
        from ark_relay.features import preupdate
        d_pu = tmpdir("corrupt-preupdate-")
        t_pu = datetime(2026, 11, 29, 8, 45, tzinfo=SERVER_TZ)
        preupdate.mark_run(d_pu, t_pu, clean=True)
        bad_pu = b"corrupt-preupdate-db-bytes"
        (d_pu / statestore.DB_FILE).write_bytes(bad_pu)
        statestore._DB_INITIALIZED.discard(str(d_pu / statestore.DB_FILE))
        err_logs.clear()
        preupdate.log.addHandler(cap)
        try:
            run_on_corrupt = preupdate.should_run(d_pu, t_pu)
            preupdate.mark_run(d_pu, t_pu, clean=True)
        finally:
            preupdate.log.removeHandler(cap)
        check("preupdate.should_run 遇损坏 state.db 返回 True 且 statestore/preupdate 均打 ERROR",
              (run_on_corrupt,
               any(n == "ark.statestore" for n, _ in err_logs),
               any(n == preupdate.log.name for n, _ in err_logs)),
              (True, True, True))
        check("preupdate 遇损坏 state.db 留存 .corrupt-* 且原损坏文件未被 mark_run 覆写清盘",
              (bool(list(d_pu.glob("state.db.corrupt-*"))), (d_pu / statestore.DB_FILE).read_bytes()),
              (True, bad_pu))

        d_lock = tmpdir("singleton-atomic-")
        cfg_lock = Config(state_dir=d_lock)
        got_lock = cli_main._acquire_singleton(cfg_lock)
        try:
            check("_acquire_singleton 原子独占建锁并写入当前 PID",
                  (got_lock is not None, (d_lock / "relay.lock").read_text(encoding="utf-8").strip()),
                  (True, str(os.getpid())))
            check("_acquire_singleton 检测到活 PID 拒绝双开", cli_main._acquire_singleton(cfg_lock), None)
        finally:
            if hasattr(got_lock, "close"):
                got_lock.close()
        # 并发启动竞态验证：8 线程同时抢同一空目录锁，只允许恰好 1 个成功（彻底消除 TOCTOU）
        d_race = tmpdir("singleton-race-")
        cfg_race = Config(state_dir=d_race)
        barrier = threading.Barrier(8)
        race_results: list[object | None] = [None] * 8

        def _race_worker(idx: int) -> None:
            barrier.wait()
            race_results[idx] = cli_main._acquire_singleton(cfg_race)

        ts_race = [threading.Thread(target=_race_worker, args=(i,)) for i in range(8)]
        for th in ts_race:
            th.start()
        for th in ts_race:
            th.join()
        winners = [r for r in race_results if r is not None]
        for w in winners:
            if hasattr(w, "close"):
                w.close()
        check("_acquire_singleton 8 线程并发抢锁仅 1 个胜出（零 TOCTOU）", len(winners), 1)
        # 陈旧死 PID 锁无需 unlink，OS 内核锁直接原子接管并覆盖为当前 PID
        d_stale = tmpdir("singleton-stale-")
        stale_lock = d_stale / "relay.lock"
        stale_lock.write_text("99999999\n", encoding="utf-8")
        stale_ino = stale_lock.stat().st_ino
        got_stale = cli_main._acquire_singleton(Config(state_dir=d_stale))
        try:
            check("_acquire_singleton 内核锁接管陈旧死 PID 锁且不 unlink（inode 不变）",
                  (got_stale is not None, stale_lock.read_text(encoding="utf-8").strip(), stale_lock.stat().st_ino == stale_ino),
                  (True, str(os.getpid()), True))
        finally:
            if hasattr(got_stale, "release"):
                got_stale.release()
    finally:
        for lg_name in ("ark.statestore", "ark.modes", "ark.shutdown", "ark.engine"):
            logging.getLogger(lg_name).removeHandler(cap)


def _part_shutdown_fsm_16_priority_truth_table():
    """③ ShutdownFSM 全 16 级优先级真值撞击 ＋ 硬锁 GO_CUT 压过 debug/alarm_hold ＋ D-1010 ＋ 1075 永不再关。"""
    from statemachine import StateMachine
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import activity, echofarm, hardlock, makeup, modes, shutdown

    check("ShutdownFSM 基于 python-statemachine.StateMachine 实现", issubclass(shutdown.ShutdownFSM, StateMachine), True)

    day = datetime(2026, 11, 28, tzinfo=SERVER_TZ)

    def at(hh: int, mm: int, ss: int = 0) -> datetime:
        return day.replace(hour=hh, minute=mm, second=ss)

    def build_env(*, evening_done: bool = True, boot_at: datetime | None = None):
        base = tmpdir("fsm-16-")
        mas = base / "AUTO-MAS"
        (mas / "config").mkdir(parents=True)
        sd = base / "state"
        sd.mkdir()
        (mas / "config" / "QueueConfig.json").write_text(json.dumps({
            "instances": [{"uid": "q_am"}, {"uid": "q_pm"}],
            "q_am": {
                "Info": {"Name": "早班", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                "SubConfigsInfo": {
                    "TimeSet": {"t1": {"Info": {"Enabled": True, "Time": "09:00"}}},
                    "QueueItem": {"i1": {"Info": {"ScriptId": "s1"}}},
                },
            },
            "q_pm": {
                "Info": {"Name": "晚班", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                "SubConfigsInfo": {
                    "TimeSet": {"t1": {"Info": {"Enabled": True, "Time": "21:30"}}},
                    "QueueItem": {"i1": {"Info": {"ScriptId": "s1"}}},
                },
            },
        }), encoding="utf-8")
        (mas / "config" / "ScriptConfig.json").write_text(json.dumps({
            "instances": [{"uid": "s1"}],
            "s1": {
                "Info": {"Name": "MAA", "Path": r"D:\MAA"},
                "type": "MaaConfig",
                "SubConfigsInfo": {"UserData": {"u1": {"Info": {"Name": "ark"}}}},
            },
        }), encoding="utf-8")
        st = State(sd)
        if evening_done:
            lp = st.ledger_path("2026-11-28")
            lp.write_text(json.dumps({
                "script": "MAA", "user": "ark", "run_id": "2026-11-28/ark/MAA-21-31-00",
                "started": at(21, 31).isoformat(), "finished": at(22, 5).isoformat(), "ok": True,
            }) + "\n", encoding="utf-8")
        cfg = Config(history_dir=base / "hist", state_dir=sd, automas_dir=mas,
                     shutdown_after_run=True, shutdown_min_uptime=600)
        b_at = boot_at if boot_at is not None else at(21, 20)
        eng = types.SimpleNamespace(
            cfg=cfg,
            state=st,
            notifier=types.SimpleNamespace(sent=[], send=lambda title, body="", alert=False, **k: eng.notifier.sent.append((title, body, alert)) or []),
            _shutdown_issued=False,
            _shutdown_issued_at=None,
            _started_at=b_at,
            _handled_any=True,
            _pending={},
            _unsent_skips=[],
            _last_wait_note="",
            _before_shutdown=None,
            _boot_time=lambda _now=None: b_at,
            _recent_entries=lambda n: shutdown._recent_entries(eng, n),
            _last_round_manual=lambda n, ents: shutdown._last_round_manual(eng, n, ents),
            _round_is_manual=lambda grp: shutdown._round_is_manual(eng, grp),
            _scripts_running=lambda: False,
            _deferred_update_busy=lambda: False,
            _report_cutoff=lambda n: at(22, 0),
            _shutdown_key=lambda n: shutdown._shutdown_key(eng, n),
            _power_off=lambda: True,
            _abort_power_off=lambda: 0,
        )
        st.mark_report_sent("2026-11-28")
        return eng, sd

    now_ok = at(22, 15)

    print("[1. 顶层优先级：off > _shutdown_issued（issued / 1075 cancelled / not-down）> hardlock > normal]")
    eng, sd = build_env()
    # 基线全绿 -> go（D-1010 无视前台活跃，零键鼠检测）
    v = shutdown.decide(eng, now_ok)
    check("D-1010 基线：晚班跑完无条件软关机 go", (v.go, v.code), (True, "go"))

    # 1) off 压过 _shutdown_issued 与 hardlock
    (sd / hardlock.LOCK_FILE).write_text(json.dumps({"locked_at": "x"}), encoding="utf-8")
    eng._shutdown_issued = True
    eng._shutdown_issued_at = at(22, 0)
    eng.cfg.shutdown_after_run = False
    check("顶层1 off 压过 issued 与 hardlock", shutdown.decide(eng, now_ok).code, "off")

    # 2) _shutdown_issued 未满 10m -> issued；满 10m 查 1075 -> cancelled 推群 1 句且永不再关；无 1075 -> not-down
    eng.cfg.shutdown_after_run = True
    check("顶层2 issued 未满 10m 压过 hardlock", shutdown.decide(eng, at(22, 5)).code, "issued")
    xml_1075 = (
        '<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">'
        '<System><EventID>1075</EventID><TimeCreated SystemTime="2026-11-28T14:01:00.000Z"/></System>'
        '<EventData><Data Name="param1">PC</Data><Data Name="param2">PC\\User</Data></EventData></Event>'
    )
    with mock.patch.object(shutdown, "shutdown_event_xml", lambda *_a, **_k: [xml_1075]):
        vc = shutdown.decide(eng, at(22, 11))
        check("顶层2 满 10m 查到 1075 -> cancelled 且给出一句简洁群报",
              (vc.go, vc.code, vc.say), (False, "cancelled", "关机被取消（22:01）"))
        # shutdown.execute_tick 推送 1 句并 forfeit 本班，之后即使去掉硬锁永不再关
        (sd / hardlock.LOCK_FILE).unlink()
        eng.state.store.pop("modes", "hardlock")
        shutdown.execute_tick(eng, at(22, 11))
        check("1075 仅进群推 1 句", len(eng.notifier.sent), 1)
        check("1075 后清空 _shutdown_issued 并 forfeit，后续判定永不再关",
              (eng._shutdown_issued, shutdown.decide(eng, at(22, 20)).code), (False, "not-shift"))
        check("再次 shutdown.execute_tick 也不再推群、不再关机",
              (shutdown.execute_tick(eng, at(22, 25)), len(eng.notifier.sent)), (False, 1))

    eng2, _ = build_env()
    eng2._shutdown_issued = True
    eng2._shutdown_issued_at = at(22, 0)
    with mock.patch.object(shutdown, "shutdown_event_xml", lambda *_a, **_k: []):
        vn = shutdown.decide(eng2, at(22, 11))
        check("顶层2 满 10m 无 1075 -> not-down", (vn.go, vn.code), (False, "not-down"))

    print("\n[2. 硬锁支路优先级：boot_unknown / 手动冷启 > uptime > running > GO_CUT(08:25-08:40) > debug > alarm_hold > go]")
    eng_hl, sd_hl = build_env(boot_at=at(8, 45))
    (sd_hl / hardlock.LOCK_FILE).write_text(json.dumps({"locked_at": "x"}), encoding="utf-8")
    # 挂上 debug + alarm_hold（有效期覆盖到第二天）
    eng_hl.state.store.set("modes", "debug_until", "2026-11-30 21:10")
    eng_hl.state.store.set("modes", "alarm_hold", {
        "until": "2026-11-30 21:10", "boot": "2026-11-30 21:20", "reason": "未修完报警",
        "created_at": "2026-11-28T09:00:00+08:00", "at": "2026-11-28T09:00:00+08:00", "boot_at": "",
    })
    t_cut = datetime(2026, 11, 29, 8, 30, tzinfo=SERVER_TZ)
    eng_hl._started_at = t_cut - timedelta(hours=2)
    # GO_CUT 在 08:25-08:40 压过 debug_active 和 alarm_hold_info 强制软关机！
    v_cut = shutdown.decide(eng_hl, t_cut)
    check("硬锁 08:30 GO_CUT 压过 debug 与 alarm_hold 强制软关机", (v_cut.go, v_cut.code), (True, hardlock.GO_CUT))
    # 但运行中脚本压过 GO_CUT
    eng_hl._scripts_running = lambda: True
    check("硬锁 running 压过 GO_CUT", shutdown.decide(eng_hl, t_cut).code, "running")
    # 开机不足 uptime 压过 running 和 GO_CUT
    eng_hl._started_at = t_cut - timedelta(seconds=60)
    check("硬锁 uptime 压过 running 与 GO_CUT", shutdown.decide(eng_hl, t_cut).code, "uptime")
    # 手动冷启（14:00）压过 uptime、running、GO_CUT -> hardlock-hold 不关机！
    eng_hl._boot_time = lambda _n=None: at(14, 0)
    check("硬锁 + 手动冷启即使在 08:30 也不关机（hardlock-hold）",
          (shutdown.decide(eng_hl, t_cut).go, shutdown.decide(eng_hl, t_cut).code), (False, "hardlock-hold"))
    # boot_unknown 同样 hardlock-hold
    eng_hl._boot_time = lambda _n=None: None
    check("硬锁 + boot_unknown -> hardlock-hold", shutdown.decide(eng_hl, t_cut).code, "hardlock-hold")
    # 恢复定时开机且在 08:20（非断电窗）：debug 压过 alarm_hold，撤 debug 后 alarm_hold 仍留机，两锁都撤 -> go
    eng_hl._boot_time = lambda _n=None: at(8, 45)
    eng_hl._started_at = at(8, 45)
    eng_hl._scripts_running = lambda: False
    t_pre = datetime(2026, 11, 29, 8, 20, tzinfo=SERVER_TZ)
    v_hl_dbg = shutdown.decide(eng_hl, t_pre)
    check("硬锁非断电窗：debug 留机", (v_hl_dbg.code, "调试模式" in v_hl_dbg.reason), ("hardlock-hold", True))
    eng_hl.state.store.pop("modes", "debug_until")
    v_hl_alm = shutdown.decide(eng_hl, t_pre)
    check("硬锁非断电窗：alarm_hold 留机", (v_hl_alm.code, "故障留机锁" in v_hl_alm.reason), ("hardlock-hold", True))
    eng_hl.state.store.pop("modes", "alarm_hold")
    check("硬锁非断电窗：两锁清空后按设计关机 go", shutdown.decide(eng_hl, t_pre).code, "go")

    print("\n[3. 正常支路 1..16 严格优先级逐级剥离撞击（每一级同时叠加全部低优先级门禁）]")
    # 构造一棵所有 16 个门禁同时拉响的场景，逐级释放第 1 -> 16 级，验证命中码严格符合 BLOCKER-05 顺序！
    eng16, sd16 = build_env()
    t16 = at(22, 15)
    key16 = shutdown._shutdown_key(eng16, t16)

    # 同时布置全部低优先级磁盘/状态门禁（16 -> 12）
    eng16.state.store.set("modes", "shutdown_skipped", key16 + modes.ALARM_SKIP_TAG)  # 16
    eng16.state.store.set("modes", "alarm_hold", {                                    # 15
        "until": "2026-11-29 08:30", "boot": "2026-11-29 08:40", "reason": "故障测试",
        "created_at": "2026-11-28T22:00:00+08:00", "at": "2026-11-28T22:00:00+08:00", "boot_at": "",
    })
    eng16.state.store.set("modes", "debug_until", "2026-11-28 23:00")                 # 13 (相对 t16=22:30 生效，验证纯判定脱离墙钟)
    eng16.state.store.pop("marks", "report:2026-11-28")                               # 12
    eng16._unsent_skips = ["skip-1"]                                                  # 7
    eng16._deferred_update_busy = lambda: True                                        # 8
    eng16._scripts_running = lambda: True                                             # 5
    eng16._started_at = t16 - timedelta(seconds=60)                                   # 3 (uptime < 600)

    gates = {
        "not_shift": ("not-shift", "手动开机"),
        "boot_imminent": "距下次定时开机太近",
        "makeup_in_flight": ["MAA"],
        "echofarm": {"name": "角", "until": "23:59"},
        "makeup_waiting": ["MaaEnd"],
        "activity_holding": "补活跃等待中",
        "shift_unfixed": ["明日方舟（基建）"],
    }

    with mock.patch.object(shutdown, "_not_shift", lambda *_a, **_k: gates["not_shift"]), \
            mock.patch.object(shutdown, "_boot_imminent", lambda *_a, **_k: gates["boot_imminent"]), \
            mock.patch.object(makeup, "in_flight", lambda *_a, **_k: gates["makeup_in_flight"]), \
            mock.patch.object(echofarm, "current", lambda *_a, **_k: gates["echofarm"]), \
            mock.patch.object(makeup, "waiting", lambda *_a, **_k: gates["makeup_waiting"]), \
            mock.patch.object(activity, "holding", lambda *_a, **_k: gates["activity_holding"]), \
            mock.patch.object(shutdown, "_shift_unfixed", lambda *_a, **_k: gates["shift_unfixed"]):
        # 1. _not_shift 先于 _boot_imminent / uptime / _scripts_running 等全部门禁
        check("Gate 01: _not_shift 压过全部 2..16（含 _scripts_running）", shutdown.decide(eng16, t16).code, "not-shift")
        gates["not_shift"] = None
        # 2. _boot_imminent
        check("Gate 02: _boot_imminent 压过 3..16", shutdown.decide(eng16, t16).code, "boot-imminent")
        gates["boot_imminent"] = ""
        # 3. uptime
        check("Gate 03: uptime 压过 4..16", shutdown.decide(eng16, t16).code, "uptime")
        eng16._started_at = at(21, 20)
        # 4. makeup.in_flight
        v4 = shutdown.decide(eng16, t16)
        check("Gate 04: makeup.in_flight 压过 5._scripts_running..16", (v4.code, "正在补跑" in v4.reason), ("makeup", True))
        gates["makeup_in_flight"] = []
        # 5. _scripts_running
        check("Gate 05: _scripts_running 压过 6..16", shutdown.decide(eng16, t16).code, "running")
        eng16._scripts_running = lambda: False
        # 6. echofarm.current
        check("Gate 06: echofarm.current 压过 7..16", shutdown.decide(eng16, t16).code, "farming")
        gates["echofarm"] = None
        # 7. pending / _unsent_skips
        check("Gate 07: pending/_unsent_skips 压过 8..16", shutdown.decide(eng16, t16).code, "pending")
        eng16._unsent_skips = []
        # 8. updating
        check("Gate 08: updating 压过 9..16", shutdown.decide(eng16, t16).code, "updating")
        eng16._deferred_update_busy = lambda: False
        # 9. makeup.waiting
        v9 = shutdown.decide(eng16, t16)
        check("Gate 09: makeup.waiting 压过 10..16", (v9.code, "补跑还没完" in v9.reason), ("makeup", True))
        gates["makeup_waiting"] = []
        # 10. activity.holding
        v10 = shutdown.decide(eng16, t16)
        check("Gate 10: activity.holding 压过 11..16", (v10.code, "补活跃等待中" in v10.reason), ("makeup", True))
        gates["activity_holding"] = ""
        # 11. _shift_unfixed
        check("Gate 11: _shift_unfixed 压过 12..16", shutdown.decide(eng16, t16).code, "shift-failed")
        gates["shift_unfixed"] = []
        # 12. report_sent
        check("Gate 12: report_sent 压过 13..16", shutdown.decide(eng16, t16).code, "report")
        eng16.state.mark_report_sent("2026-11-28")
        # 13. debug_active
        check("Gate 13: debug_active 压过 14..16", shutdown.decide(eng16, t16).code, "debug")
        eng16.state.store.pop("modes", "debug_until")
        # 14. skip_next_shutdown (raw_skip == key) 必须排在 15.alarm_hold_info 之前！
        eng16.state.store.set("modes", "shutdown_skipped", key16)
        v14 = shutdown.decide(eng16, t16)
        check("Gate 14: 人工 skip (raw_skip == key) 压过 15.alarm_hold_info", (v14.code, "下次跑完不关机" in v14.reason), ("skipped", True))
        # 恢复为 |alarm 标签，进入 15.alarm_hold_info
        eng16.state.store.set("modes", "shutdown_skipped", key16 + modes.ALARM_SKIP_TAG)
        # 15. alarm_hold_info 压过 16.|alarm
        check("Gate 15: alarm_hold_info 压过 16.|alarm", shutdown.decide(eng16, t16).code, "alarm-hold")
        eng16.state.store.pop("modes", "alarm_hold")
        # 16. raw_skip == key + "|alarm"
        v16 = shutdown.decide(eng16, t16)
        check("Gate 16: |alarm 跳过标记拦住 go", (v16.code, "故障留机锁到期" in v16.reason), ("skipped", True))
        eng16.state.store.pop("modes", "shutdown_skipped")
        # 全部 16 关清零 -> go!
        check("All 16 clear -> go", shutdown.decide(eng16, t16).code, "go")

        # 回归验证：ShutdownFSM.n13_debug_active 统一传入 self.now，彻底脱离真实墙钟
        eng16.state.store.set("modes", "debug_until", "2026-11-28 22:30")
        check("n13_debug_active(now)：22:25 在截止前判 debug", shutdown.decide(eng16, at(22, 25)).code, "debug")
        check("n13_debug_active(now)：22:35 过截止点判 go（不受墙钟干扰）", shutdown.decide(eng16, at(22, 35)).code, "go")
        eng16.state.store.pop("modes", "debug_until")


def _part_runwatch_liveness_and_hardcap():
    """runwatch 活跃度停滞检测 ＋ 单任务客观硬上限（不误报健康慢跑、不被污染基线掩盖真卡死、封顶死循环刷日志）。"""
    from ark_relay.core import engine as eng_mod, texts
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import machinecheck as _mc, runwatch

    _mc.load()
    saved_mc = dict(_mc.CHECKS)
    _mc.CHECKS.clear()
    try:
        base = tmpdir("rw-live-")
        mas = base / "AUTO-MAS"
        (mas / "config").mkdir(parents=True)
        (mas / "debug").mkdir()
        (mas / "config" / "QueueConfig.json").write_text(json.dumps({
            "instances": [{"uid": "q_am", "type": "QueueConfig"}],
            "q_am": {
                "Info": {"Name": "早班", "TimeEnabled": True},
                "SubConfigsInfo": {
                    "TimeSet": {"0": {"Info": {"Enabled": True, "Time": "09:00"}}},
                    "QueueItem": {"0": {"Info": {"ScriptId": "s1"}}},
                },
            },
        }), encoding="utf-8")
        (mas / "config" / "ScriptConfig.json").write_text(json.dumps({"instances": []}), encoding="utf-8")
        (mas / "debug" / "app.log").write_text("", encoding="utf-8")

        def mk_eng():
            sd = tmpdir("rw-sd-")
            cfg = Config(history_dir=base / "hist", state_dir=sd, automas_dir=mas)
            sent: list = []
            e = eng_mod.Engine(
                cfg,
                source=types.SimpleNamespace(fetch=lambda seen: []),
                state=State(sd),
                notifier=types.SimpleNamespace(sent=sent, send=lambda t, b="", alert=False, **k: sent.append((t, b, alert)) or []),
            )
            e._scripts_running = lambda: True
            return e, sent

        def at(hh: int, mm: int) -> datetime:
            return datetime(2026, 11, 28, hh, mm, tzinfo=SERVER_TZ)

        print("[1. 健康慢跑超过旧 7 天基线（60+30=90m），日志仍在推进且未达硬上限 -> 0 误报]")
        e1, sent1 = mk_eng()
        live_snap = {"tasks": [{
            "taskId": "live-1", "mode": "AutoProxy", "queueId": "q_am",
            "log": "2026-11-28 10:43:10 正在打周本第 2 轮...",
            "task_info": [{"name": "MAA", "status": "完成"}, {"name": "OK-WW", "status": "运行"}],
        }]}
        with mock.patch.object(runwatch, "planned_minutes", lambda *a: (60, 7)):
            runwatch.check_overrun(e1, at(10, 45), live_snap)
        check("健康慢跑（105m > 旧基线 90m，但日志 2 分钟前仍在推进且 < 150m 硬上限）：不误报", sent1, [])

        print("\n[2. 上周一异常长跑把旧基线拉高到 220m，今天脚本 09:20 卡死 25 分钟 -> 立刻报停滞不干等 13:10]")
        e2, sent2 = mk_eng()
        stalled_snap = {"tasks": [{
            "taskId": "stall-1", "mode": "AutoProxy", "queueId": "q_am",
            "log": "2026-11-28 09:20:00 卡在加载界面...",
            "task_info": [{"name": "MAA", "status": "完成"}, {"name": "OK-WW", "status": "运行"}],
        }]}
        with mock.patch.object(runwatch, "planned_minutes", lambda *a: (220, 7)):
            runwatch.check_overrun(e2, at(9, 45), stalled_snap)
        check("被上周一 220m 污染基线时，09:45 停滞 25 分钟仍立刻告警", len(sent2), 1)
        check("告警正文说明停滞且过人话闸门（无术语「进程」）",
              ("活跃度停滞检测" in sent2[0][1], texts.plain(sent2[0][1])), (True, []))

        print("\n[3. 死循环刷屏日志超过单任务客观硬上限（OK-WW 150m）-> 即使日志每秒在更新仍强制告警]")
        e3, sent3 = mk_eng()
        loop_snap = {"tasks": [{
            "taskId": "loop-1", "mode": "AutoProxy", "queueId": "q_am",
            "log": "2026-11-28 11:34:55 重试点击按钮中...",
            "task_info": [{"name": "OK-WW", "status": "运行"}],
        }]}
        with mock.patch.object(runwatch, "planned_minutes", lambda *a: (220, 7)):
            runwatch.check_overrun(e3, at(11, 35), loop_snap)
        check("日志刷屏但超过 OK-WW 150m 客观硬上限 -> 强制告警", len(sent3), 1)
        check("告警正文写明客观硬上限且过人话闸门",
              ("客观硬上限触发" in sent3[0][1], texts.plain(sent3[0][1])), (True, []))

        print("\n[4. D-07 死循环刷屏短任务（计划 20m，deadline=50m）：超过活跃延展上限（+30m=80m）即告警，不干等到 90m 硬上限]")
        e4, sent4 = mk_eng()
        spam_snap = {"tasks": [{
            "taskId": "spam-1", "mode": "AutoProxy", "queueId": "q_am",
            "log": "2026-11-28 10:24:55 正在重试点击...",
            "task_info": [{"name": "MAA", "status": "运行"}],
        }]}
        with mock.patch.object(runwatch, "planned_minutes", lambda *a: (20, 7)):
            # 10:10 = 70m（deadline 50m + 20m < +30m 延展上限）：健康慢跑仍不误报
            runwatch.check_overrun(e4, at(10, 10), {"tasks": [{
                "taskId": "spam-1", "mode": "AutoProxy", "queueId": "q_am",
                "log": "2026-11-28 10:09:50 仍在正常打关...",
                "task_info": [{"name": "MAA", "status": "运行"}],
            }]})
            check("D-07 延展宽限内（70m < 80m）健康慢跑不误报", sent4, [])
            # 10:25 = 85m（超过 deadline 50m + 30m = 80m，仍低于 MAA 90m 硬上限）：立即告警
            runwatch.check_overrun(e4, at(10, 25), spam_snap)
        check("D-07 超过活跃延展上限（85m >= 80m）即使日志刷屏也立即告警", len(sent4), 1)
        check("D-07 告警正文说明活跃延展封顶且过人话闸门",
              ("活跃延展封顶" in sent4[0][1], texts.plain(sent4[0][1])), (True, []))
    finally:
        _mc.CHECKS.update(saved_mc)


def _part_cross_year_iso_timestamps():
    """④ 跨年 12-31 23:59 → 01-01 00:01 时间戳解析零误判（deploy_watch / arklog / evidence_pull）＋全仓带年份输出。"""
    from ark_relay import __main__ as cli_main
    from ark_relay.core import engine as engine_mod
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import modes
    import app_main

    dw = _load_script("deploy_watch_wal_test", "scripts/windows/deploy_watch.py")
    ak = _load_script("arklog_wal_test", "scripts/mac/lib/arklog.py")
    ep = _load_script("evidence_pull_wal_test", "scripts/mac/lib/evidence_pull.py")

    print("[1. deploy_watch 跨年 12-31 23:59 → 01-01 00:01（无年份旧行与完整 ISO-8601 行均零误回滚）]")
    legacy_nye = (
        "12-31 23:58:00 INFO    ark.service  服务模式启动，旧进程\n"
        "12-31 23:59:50 INFO    ark.service  服务模式启动，监视 D:\\ark\\automas\\history\n"
        "01-01 00:00:05 INFO    ark.service  开机自检 14 项全部成立\n"
        "01-01 00:00:08 INFO    ark.service  已挂上 AUTO-MAS 进程句柄，它一退出立即拉起\n"
    )
    iso_nye = (
        "2026-12-31 23:58:00 INFO    ark.service  服务模式启动，旧进程\n"
        "2026-12-31 23:59:50 INFO    ark.service  服务模式启动，监视 D:\\ark\\automas\\history\n"
        "2027-01-01 00:00:05 INFO    ark.service  开机自检 14 项全部成立\n"
        "2027-01-01 00:00:08 INFO    ark.service  已挂上 AUTO-MAS 进程句柄，它一退出立即拉起\n"
    )
    since_nye = datetime(2026, 12, 31, 23, 59, 30)
    for label, text in (("旧无年份跨年日志", legacy_nye), ("完整 ISO-8601 跨年日志", iso_nye)):
        lines = dw.lines_since(text, since_nye)
        check(f"deploy_watch {label} 精确切出 3 行（剔除 23:58 旧进程，保留 01-01 新年行）", len(lines), 3)
        verdict, _why = dw.judge(lines, pids=[100], states=["RUNNING"], events=[], elapsed=30, total=120)
        check(f"deploy_watch {label} 判定 ok（零误回滚）", verdict, "ok")

    # 反向：元旦 00:00:10 开始盯，去年 12-31 23:59:50 的旧行必须剔除
    since_jan1 = datetime(2027, 1, 1, 0, 0, 10)
    rev_log = (
        "12-31 23:59:50 INFO    ark.service  服务模式启动，去年旧进程\n"
        "01-01 00:00:15 INFO    ark.service  服务模式启动，今年新进程\n"
    )
    rev_lines = dw.lines_since(rev_log, since_jan1)
    check("元旦 00:00:10 起盯：去年 12-31 23:59:50 旧行准确剔除", len(rev_lines) == 1 and "今年新进程" in rev_lines[0], True)

    # 年中读到 8 个月前的无年份旧行绝不误判为明年
    mid_lines = dw.lines_since("02-15 10:00:00 INFO    ark.service  老日志\n10-10 16:28:05 INFO    ark.service  新日志\n",
                               datetime(2026, 10, 10, 16, 28, 0))
    check("10 月盯部署：2 月旧行绝不误推到明年", len(mid_lines) == 1 and "新日志" in mid_lines[0], True)

    # 闰年 2028-02-29
    leap_lines = dw.lines_since("02-28 23:58:00 INFO x\n02-29 00:01:00 INFO leap\n", datetime(2028, 2, 28, 23, 59, 0))
    check("闰年 02-28 → 02-29 正确解析", len(leap_lines) == 1 and "leap" in leap_lines[0], True)

    # 回归验证：tz-aware ref / since 传入 _resolve_short_year 与 lines_since 零 TypeError
    since_nye_aware = datetime(2026, 12, 31, 23, 59, 30, tzinfo=SERVER_TZ)
    check("deploy_watch._resolve_short_year 支持 tz-aware ref 跨年推算",
          dw._resolve_short_year(1, 1, 0, 0, 5, since_nye_aware), datetime(2027, 1, 1, 0, 0, 5))
    aware_lines = dw.lines_since(legacy_nye, since_nye_aware)
    check("deploy_watch.lines_since 支持 tz-aware since 零 TypeError", len(aware_lines), 3)

    print("\n[2. arklog.py 跨年解析（完整 ISO-8601 + 旧无年份跨年推算）]")
    check("arklog.parse_ts 带年份 ISO-8601", ak.parse_ts("2027-01-01 00:01:00 INFO ok"), datetime(2027, 1, 1, 0, 1, 0))
    check("arklog.parse_ts 12-31 推算 01-01 为次年",
          ak.parse_ts("01-01 00:01:00 INFO ok", ref=datetime(2026, 12, 31, 23, 59, 0)),
          datetime(2027, 1, 1, 0, 1, 0))
    check("arklog.parse_ts 01-01 回看 12-31 为上年",
          ak.parse_ts("12-31 23:59:00 INFO old", ref=datetime(2027, 1, 1, 0, 1, 0)),
          datetime(2026, 12, 31, 23, 59, 0))
    check("arklog._resolve_short_year 与 parse_ts 支持 tz-aware ref 零 TypeError",
          (ak._resolve_short_year(1, 1, 0, 1, 0, datetime(2026, 12, 31, 23, 59, 0, tzinfo=SERVER_TZ)),
           ak.parse_ts("12-31 23:59:00 INFO old", ref=datetime(2027, 1, 1, 0, 1, 0, tzinfo=SERVER_TZ))),
          (datetime(2027, 1, 1, 0, 1, 0), datetime(2026, 12, 31, 23, 59, 0)))
    d_ak = tmpdir("ak-nye-")
    f_ak = d_ak / "relay.log"
    f_ak.write_text("12-31 23:50:00 INFO before\n12-31 23:59:30 INFO hit1\n01-01 00:01:00 INFO hit2\n", encoding="utf-8")
    # 模拟时间在 2026-12-31 之后（2026-11-29 系统时钟下测试历史跨年 2025-12-31 → 2026-01-01）
    got_ak = ak.since(f_ak, "23:59:00", on=date(2025, 12, 31))
    check("arklog.since 历史跨年 12-31 23:59 → 01-01 00:01 全部命中", len(got_ak), 2)

    print("\n[3. evidence_pull.py 跨年切片（完整 ISO-8601 + 旧无年份跨年推算）]")
    f_ep = tmpdir("ep-nye-") / "relay.log"
    f_ep.write_text(
        "12-31 23:40:00 INFO too-early\n"
        "12-31 23:59:10 INFO legacy-nye\n"
        "01-01 00:01:20 INFO legacy-jan1\n"
        "2027-01-01 00:02:30 INFO iso-jan1\n"
        "01-01 00:30:00 INFO too-late\n",
        encoding="utf-8",
    )
    win = ep.parse_window("2026-12-31", ["23:50", "00:10"])
    sliced = ep.slice_lines(f_ep, win).splitlines()
    check("evidence_pull 跨年窗口 23:50-00:10 精确切出 3 行（兼容旧行与新 ISO 行）",
          [ln.split()[-1] for ln in sliced], ["legacy-nye", "legacy-jan1", "iso-jan1"])

    print("\n[4. 全仓日志与持久化输出均带 4 位年份 ISO-8601]")
    main_src = (_RELAY / "ark_relay" / "__main__.py").read_text(encoding="utf-8")
    app_src = (_RELAY / "app_main.py").read_text(encoding="utf-8")
    check("__main__.py datefmt 带年份", 'datefmt="%Y-%m-%d %H:%M:%S"' in main_src, True)
    check("app_main.py datefmt 带年份", 'datefmt="%Y-%m-%d %H:%M:%S"' in app_src, True)
    _ = cli_main, app_main  # 确保导入成功

    d_ts = tmpdir("iso-emit-")
    t_emit = datetime(2026, 12, 31, 23, 59, 58, tzinfo=SERVER_TZ)
    engine_mod._note_other_modes_in(
        d_ts, None,
        {"tasks": [{"taskId": "t1", "mode": "ScriptConfig", "task_info": [{"name": "MAA", "status": "运行"}]}]},
        True, t_emit,
    )
    busy_at = json.loads((d_ts / engine_mod.BUSY_FILE).read_text(encoding="utf-8"))["seen"][0]["at"]
    check("engine._note_other_modes_in 输出完整带年份时间戳", busy_at, "2026-12-31 23:59:58")

    modes.add_receipt(d_ts, "test_iso", True, "ok", sent=int(t_emit.timestamp()))
    rc = modes.receipts(d_ts)[-1]
    check("modes.add_receipt at/sent 保持 %m-%d %H:%M 兼容 ark-remote 且增量附加带年份 at_iso/sent_iso",
          (len(rc["at"]) == 11, rc["sent"], len(rc["at_iso"]) == 19 and rc["at_iso"][4] == "-", rc["sent_iso"]),
          (True, "12-31 23:59", True, "2026-12-31 23:59:58"))

    # _skip_receipt 当日去重优先读 at_iso（区分跨年同月日），同时兼容旧无年份 at 行
    d_dedup = tmpdir("receipt-dedup-")
    now_bj = datetime.now(tz=SERVER_TZ)
    prev_year_iso = f"{now_bj.year - 1}-{now_bj:%m-%d} 08:00:00"
    (d_dedup / modes._RECEIPTS).write_text(json.dumps([
        {"at": now_bj.strftime("%m-%d %H:%M"), "at_iso": prev_year_iso,
         "action": "skip_today", "ok": False, "text": "跨年同月日旧回执"},
        {"at": now_bj.strftime("%m-%d %H:%M"),
         "action": "skip_today", "ok": False, "text": "旧无年份当日回执"},
    ], ensure_ascii=False), encoding="utf-8")
    modes._skip_receipt(d_dedup, "skip_today", False, "跨年同月日旧回执")
    modes._skip_receipt(d_dedup, "skip_today", False, "跨年同月日旧回执")
    modes._skip_receipt(d_dedup, "skip_today", False, "旧无年份当日回执")
    got_dedup = modes.receipts(d_dedup)
    check("_skip_receipt 跨年同月日按 at_iso 不误去重、同年当日去重、兼容旧无年份行",
          (sum(1 for r in got_dedup if r["text"] == "跨年同月日旧回执"),
           sum(1 for r in got_dedup if r["text"] == "旧无年份当日回执")),
          (2, 1))

    # machinechecks 与 selfcheck 兼容新带年份 ISO relay.log 与旧无年份行（且 selfcheck 按年份隔离去年同月日）
    from ark_relay.features import machinechecks, selfcheck
    iso_log = (
        "2025-11-29 09:00:00 ERROR   ark.engine  去年同月日旧错\n"
        "2026-11-29 09:00:00 INFO    ark.service  服务模式启动\n"
        "2026-11-29 09:00:05 INFO    ark.service  开机自检 14 项全部成立\n"
    )
    recs = machinechecks.records(iso_log)
    check("machinechecks.records 解析带年份 ISO relay.log",
          (len(recs), recs[1].md, recs[1].hms), (3, "11-29", "09:00:00"))
    dl_lines = selfcheck.daily_lines("2026-11-29", iso_log)
    check("selfcheck.daily_lines 忽略去年同月日 ISO 报错，仅计当年",
          any("没有报错" in ln for ln in dl_lines), True)


def _part_prune_evidence_dir():
    """⑤ prune_evidence_dir 按「保留天数 + 总容量上限」双闸门精准轮转清理旧证据。"""
    from ark_relay.core.statestore import prune_evidence_dir

    ev = tmpdir("ev-prune-")
    now = 1_800_000_000.0
    day_s = 86400.0

    def mk_file(rel: str, size: int, age_days: float) -> Path:
        p = ev / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"X" * size)
        ts = now - age_days * day_s
        os.utime(p, (ts, ts))
        return p

    # 1. 受保护索引/凭证文件（哪怕很旧也绝不能删）
    mk_file("index.jsonl", 200, age_days=120)
    mk_file("gofile.json", 100, age_days=120)

    # 2. daily/ 按逐文件评估（一个 20 天前过期应删，一个 2 天前保留）
    mk_file("daily/relay-old.log", 1000, age_days=20)
    mk_file("daily/relay-fresh.log", 1000, age_days=2)

    # 3. 运行证据子目录：
    #    - run_expired: 18 天前，超过 14 天应被第一轮直接清掉
    #    - run_d10: 10 天前，4000 B（未过期，但会被容量上限第二轮最旧优先清掉）
    #    - run_d5:  5 天前，4000 B（未过期，也会被容量上限第二轮清掉）
    #    - run_d1:  1 天前，3000 B（最新，保留！）
    #    - run_nested_fresh: 目录自身 mtime 设为 25 天前，但内部最新文件是 1 天前 -> 不得被第一轮误删！
    mk_file("run_expired/bundle/a.bin", 5000, age_days=18)
    os.utime(ev / "run_expired", (now - 18 * day_s, now - 18 * day_s))

    mk_file("run_d10/bundle/a.bin", 4000, age_days=10)
    os.utime(ev / "run_d10", (now - 10 * day_s, now - 10 * day_s))

    mk_file("run_d5/bundle/a.bin", 4000, age_days=5)
    os.utime(ev / "run_d5", (now - 5 * day_s, now - 5 * day_s))

    mk_file("run_d1/bundle/a.bin", 3000, age_days=1)
    os.utime(ev / "run_d1", (now - 1 * day_s, now - 1 * day_s))

    mk_file("run_nested_fresh/bundle/fresh.bin", 1000, age_days=1)
    os.utime(ev / "run_nested_fresh", (now - 25 * day_s, now - 25 * day_s))

    # 设定 max_days=14, max_bytes=6000：
    # 第一轮删除 daily/relay-old.log (1000) + run_expired (5000) -> 剩余 300 + 1000 + 4000 + 4000 + 3000 + 1000 = 13300 B
    # 第二轮最旧优先删除 run_d10 (4000 -> 9300 B) + run_d5 (4000 -> 5300 B <= 6000 B)，停止！
    res = prune_evidence_dir(ev, max_days=14, max_bytes=6000, now=now)
    check("共精确删除 4 项（2 项过期 + 2 项超容量最旧）", res["removed"], 4)
    check("删除清单精确命中预期 4 项", sorted(res["removed_paths"]),
          sorted(["daily/relay-old.log", "run_expired", "run_d10", "run_d5"]))
    check("释放字节数精确为 14000", res["freed_bytes"], 14000)
    check("剩余字节数压回 6000 上限以内（精确 5300）", res["remaining_bytes"], 5300)
    check("受保护 index.jsonl 与 gofile.json 完好保留",
          ((ev / "index.jsonl").is_file(), (ev / "gofile.json").is_file()), (True, True))
    check("最新证据（daily/relay-fresh.log、run_d1、run_nested_fresh）全部保留",
          ((ev / "daily" / "relay-fresh.log").is_file(),
           (ev / "run_d1" / "bundle" / "a.bin").is_file(),
           (ev / "run_nested_fresh" / "bundle" / "fresh.bin").is_file()),
          (True, True, True))

    # 幂等性：紧接着再跑一次 0 删除
    res2 = prune_evidence_dir(ev, max_days=14, max_bytes=6000, now=now)
    check("二次调用幂等（0 删除）", (res2["removed"], res2["remaining_bytes"]), (0, 5300))

    # 空目录/不存在目录安全返回 0
    check("不存在目录安全返回 0", prune_evidence_dir(ev / "no-such-dir")["removed"], 0)


def _part_d1_signoff_regressions():
    """⑥ 独立验收回归锁死：read_only 零写盘/555目录、texts.plain 全零违规、D-31 回到S0、符号链接防误删、坏回执 _UNWRITTEN。"""
    from ark_relay import __main__ as cli_main
    from ark_relay.core import engine as engine_mod, statestore, texts
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.statestore import StateCorruptError, StateStore, prune_evidence_dir
    from ark_relay.features import modes, shutdown

    print("[1. BLOCKER-1 (V4.3/V4.4): read_only=True 可写目录零 -shm/-wal ＋ chmod 555 目录干净读出]")
    d_ro = tmpdir("ro-wal-clean-")
    StateStore(d_ro).set("versions", "code", "wal-ro-clean")
    before_names = sorted(p.name for p in d_ro.iterdir())
    check("写完关闭后仅留 state.db 与 state.json（无残留副文件）", before_names, ["state.db", "state.json"])

    statestore._LAST_GOOD.pop(str(d_ro / statestore.DB_FILE), None)
    statestore._DB_INITIALIZED.discard(str(d_ro / statestore.DB_FILE))
    val_writable = StateStore(d_ro, read_only=True).get("versions", "code")
    after_writable = sorted(p.name for p in d_ro.iterdir())
    check("V4.4 可写目录 read_only=True 读出原值且零生成 -shm/-wal",
          (val_writable, after_writable), ("wal-ro-clean", before_names))

    # V4.3: chmod 444 文件 + chmod 555 目录（清缓存后再只读打开，绝不误报 StateCorruptError）
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        for p in d_ro.iterdir():
            p.chmod(0o444)
        d_ro.chmod(0o555)
        try:
            statestore._LAST_GOOD.pop(str(d_ro / statestore.DB_FILE), None)
            statestore._SWEPT.discard(str(d_ro))
            statestore._DB_INITIALIZED.discard(str(d_ro / statestore.DB_FILE))
            val_555 = StateStore(d_ro, read_only=True).get("versions", "code")
            check("V4.3 chmod 555 目录 read_only=True 干净读出且不误报损坏", val_555, "wal-ro-clean")
        finally:
            d_ro.chmod(0o755)
            for p in d_ro.iterdir():
                p.chmod(0o644)

        # V4.3b: chmod 555 目录且存在非空 -wal（有未合并提交帧）时，read_only=True 通过临时快照读出最新 WAL 提交且不碰原目录
        d_live = tmpdir("ro-wal-live-src-")
        StateStore(d_live).set("versions", "code", "base-v1")
        live_conn = sqlite3.connect(str(d_live / statestore.DB_FILE), isolation_level=None)
        d_snap = tmpdir("ro-wal-555-active-")
        try:
            live_conn.execute("PRAGMA journal_mode=WAL")
            live_conn.execute("PRAGMA wal_autocheckpoint=0")
            live_conn.execute("BEGIN IMMEDIATE")
            live_conn.execute(
                "INSERT OR REPLACE INTO kv(section, key, value, updated_at) VALUES ('versions', 'code', '\"wal-uncheckpointed\"', '2026-11-29T00:00:00+08:00')"
            )
            live_conn.execute("COMMIT")
            shutil.copyfile(d_live / statestore.DB_FILE, d_snap / statestore.DB_FILE)
            shutil.copyfile(d_live / (statestore.DB_FILE + "-wal"), d_snap / (statestore.DB_FILE + "-wal"))
            d_snap_shm = tmpdir("ro-wal-555-shm-")
            shutil.copyfile(d_live / statestore.DB_FILE, d_snap_shm / statestore.DB_FILE)
            shutil.copyfile(d_live / (statestore.DB_FILE + "-wal"), d_snap_shm / (statestore.DB_FILE + "-wal"))
            if (d_live / (statestore.DB_FILE + "-shm")).is_file():
                shutil.copyfile(d_live / (statestore.DB_FILE + "-shm"), d_snap_shm / (statestore.DB_FILE + "-shm"))
        finally:
            live_conn.close()
        snap_before = sorted(p.name for p in d_snap.iterdir())
        for p in d_snap.iterdir():
            p.chmod(0o444)
        d_snap.chmod(0o555)
        try:
            statestore._LAST_GOOD.pop(str(d_snap / statestore.DB_FILE), None)
            statestore._SWEPT.discard(str(d_snap))
            val_wal_555 = StateStore(d_snap, read_only=True).get("versions", "code")
            check("chmod 555 + 非空 -wal（无 -shm）：read_only=True 读到最新 WAL 提交且原目录零写盘",
                  (val_wal_555, sorted(p.name for p in d_snap.iterdir())),
                  ("wal-uncheckpointed", snap_before))
        finally:
            d_snap.chmod(0o755)
            for p in d_snap.iterdir():
                p.chmod(0o644)

        snap_shm_before = sorted(p.name for p in d_snap_shm.iterdir())
        for p in d_snap_shm.iterdir():
            p.chmod(0o444)
        d_snap_shm.chmod(0o555)
        try:
            statestore._LAST_GOOD.pop(str(d_snap_shm / statestore.DB_FILE), None)
            statestore._SWEPT.discard(str(d_snap_shm))
            val_shm_555 = StateStore(d_snap_shm, read_only=True).get("versions", "code")
            check("chmod 555 + 非空 -wal + 只读 -shm：read_only=True 读到最新 WAL 提交且原目录零写盘",
                  (val_shm_555, sorted(p.name for p in d_snap_shm.iterdir())),
                  ("wal-uncheckpointed", snap_shm_before))
        finally:
            d_snap_shm.chmod(0o755)
            for p in d_snap_shm.iterdir():
                p.chmod(0o644)

        # V4.3c: chmod 555 目录里真正损坏的 state.db 仍必须 fail-closed 抛 StateCorruptError 且不写 .corrupt-*
        d_bad555 = tmpdir("ro-wal-bad-555-")
        (d_bad555 / statestore.DB_FILE).write_bytes(b"NOT-A-VALID-SQLITE-HEADER")
        (d_bad555 / statestore.DB_FILE).chmod(0o444)
        d_bad555.chmod(0o555)
        try:
            bad555_err = ""
            try:
                StateStore(d_bad555, read_only=True).get("versions", "code")
            except StateCorruptError as exc:
                bad555_err = type(exc).__name__
            check("chmod 555 真损坏 state.db 仍 fail-closed 抛 StateCorruptError 且不落盘副本",
                  (bad555_err, sorted(p.name for p in d_bad555.iterdir())),
                  ("StateCorruptError", [statestore.DB_FILE]))
        finally:
            d_bad555.chmod(0o755)
            (d_bad555 / statestore.DB_FILE).chmod(0o644)

    print("\n[2. BLOCKER-2 (V9.6/V12.2): 全部新增/修改对外文案过 texts.plain() == [] 人话闸门]")
    d_bad_msg = tmpdir("plain-corrupt-")
    (d_bad_msg / statestore.DB_FILE).write_bytes(b"BROKEN-DB")
    now_p = datetime(2026, 11, 29, 22, 0, tzinfo=SERVER_TZ)
    hold_corrupt = modes.alarm_hold_info(d_bad_msg, now_p) or {}
    hold_reason = str(hold_corrupt.get("reason") or "")
    check("modes.alarm_hold_info 损坏提示过 texts.plain()", (hold_reason, texts.plain(hold_reason)),
          ("留机锁状态暂时读不出", []))
    verdict_hold_reason = f"故障留机锁开着，先不关机：{hold_reason}"
    check("ShutdownFSM alarm_hold Verdict.reason 过 texts.plain()", texts.plain(verdict_hold_reason), [])
    check("alarm_hold_expired_body / alarm_early_shutdown_body 带损坏原因过 texts.plain()",
          (texts.plain(texts.alarm_hold_expired_body(hold_reason, "08:45", True)),
           texts.plain(texts.alarm_early_shutdown_body(hold_reason, "08:35", "系统日志里没写原因"))),
          ([], []))

    broken_eng = types.SimpleNamespace(
        state=types.SimpleNamespace(store=types.SimpleNamespace(
            get=lambda *a, **k: (_ for _ in ()).throw(StateCorruptError("boom")),
        )),
    )
    forfeit_msg = shutdown._forfeited(broken_eng, [{"name": "晚班", "due": now_p}])
    check("shutdown._forfeited 损坏提示过 texts.plain()", (forfeit_msg, texts.plain(forfeit_msg)),
          ("状态记录暂时读不出，保守不关机", []))
    check("ShutdownFSM not-shift 包裹 _forfeited 过 texts.plain()",
          texts.plain(f"不是早班/晚班跑完，不关机（{forfeit_msg}）"), [])

    dbg_msg = shutdown._safe_debug_until(d_bad_msg)
    check("shutdown._safe_debug_until 损坏提示过 texts.plain()",
          texts.plain(f"硬锁中；调试模式开着（到 {dbg_msg}），到点就按设计关机"), [])

    # V9.6: __main__._acquire_singleton 活锁报错行纯白话中文（无 pid / 进程）
    d_sig_plain = tmpdir("singleton-plain-")
    cfg_sig = Config(state_dir=d_sig_plain)
    first_lock = cli_main._acquire_singleton(cfg_sig)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(buf):
            second_lock = cli_main._acquire_singleton(cfg_sig)
    finally:
        if hasattr(first_lock, "close"):
            first_lock.close()
    stderr_line = buf.getvalue().strip()
    check("V9.6 单实例拒启提示纯白话中文（无 pid，texts.plain() == []）",
          (second_lock is None, "编号 " in stderr_line, "pid" not in stderr_line.lower(), texts.plain(stderr_line)),
          (True, True, True, []))

    print("\n[3. MEDIUM-1 (V2.7): D-31 回退旧版改回历史快照 S0 时精准检测并重迁，正常重启零误重迁]")
    d_v27 = tmpdir("wal-rb-s0-")
    s_v27 = StateStore(d_v27)
    s_v27.set("versions", "code", "v2")
    s_v27.set("queues", "phone_seen", ["m1"])
    json_v27 = d_v27 / statestore.FILE
    db_v27 = d_v27 / statestore.DB_FILE
    s0_text = json_v27.read_text(encoding="utf-8")
    # 升级态写入 S1（挂 skip_next_shutdown + 新 phone_seen + 新 alerted）
    s_v27.set("modes", "skip_next_shutdown", True)
    s_v27.set("queues", "phone_seen", ["m1", "m2"])
    s_v27.set("marks", "alerted:2026-11-28", ["k-db-only"])
    # 模拟回退 v1 并把状态改回 S0（mtime 更晚）
    json_v27.write_text(s0_text, encoding="utf-8")
    t_future = max(db_v27.stat().st_mtime, time.time()) + 20.0
    os.utime(json_v27, (t_future, t_future))
    statestore._SWEPT.discard(str(d_v27))
    statestore._LAST_GOOD.pop(str(db_v27), None)
    s_v27_re = StateStore(d_v27)
    check("V2.7 回退改回 S0：skip_next_shutdown 准确清除，不再被历史哈希表掩盖",
          s_v27_re.get("modes", "skip_next_shutdown"), None)
    check("V2.7 回退改回 S0：phone_seen 与 alerted:* 仍并集保留不丢记号",
          (s_v27_re.get("queues", "phone_seen"), s_v27_re.get("marks", "alerted:2026-11-28")),
          (["m1", "m2"], ["k-db-only"]))
    baks_after_rb = len(list(d_v27.glob("state.db.pre-reimport-*.bak")))
    # 紧接着正常重启（哪怕 state.json mtime 略晚）绝不重复重迁
    t_future2 = max(db_v27.stat().st_mtime, time.time()) + 30.0
    os.utime(json_v27, (t_future2, t_future2))
    statestore._SWEPT.discard(str(d_v27))
    _ = StateStore(d_v27)
    check("V2.7 重迁后正常重启不再新增重迁备份",
          len(list(d_v27.glob("state.db.pre-reimport-*.bak"))), baks_after_rb)

    print("\n[4. MEDIUM-2 (V10.5): prune_evidence_dir 全程 lstat，外部大文件符号链接绝不撑爆配额误删本地证据]")
    if os.name != "nt":
        d_sym_base = tmpdir("ev-symlink-")
        ext_huge = d_sym_base / "huge_external.bin"
        ext_huge.write_bytes(b"H" * 100_000)
        ev_sym = d_sym_base / "evidence"
        ev_sym.mkdir()
        now_sym = time.time()
        os.utime(ext_huge, (now_sym - 60, now_sym - 60))

        legit = ev_sym / "legit_recent.zip"
        legit.write_bytes(b"L" * 5_000)
        os.utime(legit, (now_sym - 3600, now_sym - 3600))

        sub_dir = ev_sym / "run_sub"
        sub_dir.mkdir()
        sub_data = sub_dir / "data.bin"
        sub_data.write_bytes(b"D" * 2_000)
        os.utime(sub_data, (now_sym - 3600, now_sym - 3600))
        os.symlink(ext_huge, sub_dir / "inner_link")

        ext_link = ev_sym / "ext_link"
        os.symlink(ext_huge, ext_link)
        # 冒充受保护文件名的符号链接也不得按受保护文件计入外部目标大小
        fake_prot = ev_sym / "index.jsonl"
        os.symlink(ext_huge, fake_prot)

        res_sym = prune_evidence_dir(ev_sym, max_days=14, max_bytes=20_000, now=now_sym)
        check("V10.5 大目标符号链接不虚增容量，绝不误删 legit_recent.zip / run_sub",
              (res_sym["removed"], res_sym["remaining_bytes"], legit.is_file(), sub_data.is_file(), ext_huge.is_file()),
              (0, 7_000, True, True, True))

        # 过期符号链接自身在第一轮按 lstat 清理，绝不伤及外部目标
        old_link = ev_sym / "expired_link"
        os.symlink(ext_huge, old_link)
        old_ts = now_sym - 20 * 86400.0
        try:
            os.utime(old_link, (old_ts, old_ts), follow_symlinks=False)
            res_exp = prune_evidence_dir(ev_sym, max_days=14, max_bytes=20_000, now=now_sym)
            check("过期符号链接可按自身 lstat 清理且外部大文件完好无损",
                  ("expired_link" in res_exp["removed_paths"], old_link.exists(), ext_huge.is_file()),
                  (True, False, True))
        except (NotImplementedError, OSError):
            pass

    print("\n[5. MEDIUM-3 (V13.1): phone-receipts.json 损坏时 engine.skip_failed 仍可见内存 _UNWRITTEN 失败回执]")
    d_v13 = tmpdir("corrupt-rcpt-unwritten-")
    rcpt_v13 = d_v13 / modes._RECEIPTS
    rcpt_v13.write_text("{corrupt-json", encoding="utf-8")
    strict_raised = False
    try:
        modes.receipts(d_v13)
    except ValueError:
        strict_raised = True
    check("V13.1 modes.receipts 仍对损坏文件保持 fail-closed 抛错", strict_raised, True)
    modes._skip_receipt(d_v13, "skip_today", False, "跳过失败测试")
    modes._skip_receipt(d_v13, "skip_today", True, "跳过已生效测试")
    check("V13.1 engine.skip_failed 读到 _UNWRITTEN 里的失败回执返 True，成功回执返 False",
          (engine_mod.skip_failed(d_v13, "跳过失败测试"), engine_mod.skip_failed(d_v13, "跳过已生效测试")),
          (True, False))
    check("V13.1 损坏的 phone-receipts.json 原文未被覆写清盘",
          rcpt_v13.read_text(encoding="utf-8"), "{corrupt-json")


def _part_corrupt_db_engine_shutdown_lifecycle():
    """⑦ 损坏 state.db 全链路主循环＋关机门禁：0 崩溃、08:30 GO_CUT 必软关机、常规班次 fail-closed、1075/超时照推、全中文人话。"""
    from ark_relay.core import engine as engine_mod, statestore, texts
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import hardlock, modes, preupdate, shutdown

    err_records: list[tuple[str, str]] = []

    class _Cap(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                err_records.append((record.name, record.getMessage()))

    cap = _Cap()
    loggers = (
        "ark.statestore", "ark.modes", "ark.shutdown", "ark.engine",
        "ark.handle", "ark.stagegate", "ark.preupdate",
    )
    for name in loggers:
        logging.getLogger(name).addHandler(cap)

    def _mk_corrupt_env(*, boot_at: datetime, shutdown_on: bool = True, report_before: bool = True,
                        morning_done: bool = True, pending_restored: bool = True):
        base = tmpdir("corrupt-life-")
        mas = base / "AUTO-MAS"
        (mas / "config").mkdir(parents=True)
        sd = base / "state"
        sd.mkdir()
        (mas / "config" / "QueueConfig.json").write_text(json.dumps({
            "instances": [{"uid": "q_am"}],
            "q_am": {
                "Info": {"Name": "早班", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                "SubConfigsInfo": {
                    "TimeSet": {"t1": {"Info": {"Enabled": True, "Time": "09:00"}}},
                    "QueueItem": {"i1": {"Info": {"ScriptId": "s1"}}},
                },
            },
        }), encoding="utf-8")
        (mas / "config" / "ScriptConfig.json").write_text(json.dumps({
            "instances": [{"uid": "s1"}],
            "s1": {
                "Info": {"Name": "MAA", "Path": r"D:\MAA"},
                "type": "MaaConfig",
                "SubConfigsInfo": {"UserData": {"u1": {"Info": {"Name": "ark"}}}},
            },
        }), encoding="utf-8")
        st = State(sd)
        if morning_done:
            day_s = boot_at.strftime("%Y-%m-%d")
            st.ledger_path(day_s).write_text(json.dumps({
                "script": "MAA", "user": "ark", "run_id": f"{day_s}/ark/MAA-09-01-00",
                "started": boot_at.replace(hour=9, minute=1).isoformat(),
                "finished": boot_at.replace(hour=9, minute=35).isoformat(),
                "ok": True,
            }) + "\n", encoding="utf-8")
        # 写入真实损坏的 state.db，并清掉缓存模拟刚读到坏盘
        db_p = sd / statestore.DB_FILE
        db_p.write_bytes(b"CORRUPT-STATE-DB")
        statestore._DB_INITIALIZED.discard(str(db_p))
        statestore._LAST_GOOD.pop(str(db_p), None)
        cfg = Config(
            history_dir=base / "hist",
            state_dir=sd,
            automas_dir=mas,
            shutdown_after_run=shutdown_on,
            shutdown_min_uptime=600,
            report_before_shutdown=report_before,
        )
        sent: list[tuple[str, str, bool]] = []
        poweroffs: list[int] = []
        eng = engine_mod.Engine(
            cfg,
            source=types.SimpleNamespace(fetch=lambda _seen: []),
            state=st,
            notifier=types.SimpleNamespace(
                sent=sent,
                send=lambda title, body="", alert=False, **k: sent.append((title, body, alert)) or [],
            ),
        )
        eng._pending_restored = pending_restored
        eng._handled_any = True
        eng._started_at = boot_at
        eng._boot_time = lambda _n=None: boot_at
        eng._scripts_running = lambda: False
        eng._power_off = lambda: (poweroffs.append(1), True)[1]
        eng._abort_power_off = lambda: 0
        return eng, sd, sent, poweroffs

    try:
        print("[1. 损坏 state.db：Engine._observe_modes / Engine.next_deadline / Engine.tick 全部 0 崩溃]")
        t_boot_prev = datetime(2026, 11, 28, 21, 20, tzinfo=SERVER_TZ)
        t_cut = datetime(2026, 11, 29, 8, 30, tzinfo=SERVER_TZ)
        eng1, sd1, _sent1, poweroffs1 = _mk_corrupt_env(
            boot_at=t_boot_prev, shutdown_on=True, report_before=True, morning_done=True,
        )
        eng1._observe_modes()
        check("_observe_modes 损坏 state.db 0 崩溃且保守记为调试生效", eng1._debug_last, True)
        # 再次调用 _observe_modes 与 next_deadline 均 0 崩溃
        eng1._observe_modes()
        _ = eng1.next_deadline(t_cut)
        check("Engine.next_deadline 损坏 state.db 0 崩溃", True, True)

        print("\n[2. 损坏 state.db + report_before_shutdown=True：08:30 GO_CUT 必须成功软关机]")
        with mock.patch("ark_relay.features.evidence.upload_daily_logs", lambda *a, **k: {"errors": []}):
            v_cut = shutdown.decide(eng1, t_cut)
            did_cut = shutdown.execute_tick(eng1, t_cut)
        check("08:30 GO_CUT 判定通过并真正执行 _power_off（0 崩溃）",
              (v_cut.go, v_cut.code, did_cut, len(poweroffs1), eng1._shutdown_issued),
              (True, hardlock.GO_CUT, True, 1, True))
        check("GO_CUT Verdict.reason 过 texts.plain()", texts.plain(v_cut.reason), [])

        # 即使开机时 _pending_restored=False（state.db 一开机就是坏的），08:30 Engine.tick() 也必须放行 GO_CUT！
        eng_boot_bad, _sd_bb, _sent_bb, poweroffs_bb = _mk_corrupt_env(
            boot_at=t_boot_prev, shutdown_on=True, report_before=True,
            morning_done=False, pending_restored=False,
        )
        check("开机损坏 state.db 启动后 _pending_restored 为 False", eng_boot_bad._pending_restored, False)
        orig_maybe = eng_boot_bad._maybe_shutdown
        eng_boot_bad._maybe_shutdown = lambda _n=None: orig_maybe(t_cut)
        with mock.patch.object(hardlock, "before_power_cut", lambda _n=None: True), \
                mock.patch("ark_relay.features.evidence.upload_daily_logs", lambda *a, **k: {"errors": []}):
            eng_boot_bad.tick()
        check("开机坏库 + skip_unread=True：08:30 Engine.tick() 仍放行 GO_CUT 软关机",
              len(poweroffs_bb), 1)

        print("\n[3. 损坏 state.db：10:00 正常早班结束必须 fail-closed 拒关机（0 崩溃）]")
        t_boot_am = datetime(2026, 11, 29, 8, 45, tzinfo=SERVER_TZ)
        t_1000 = datetime(2026, 11, 29, 10, 0, tzinfo=SERVER_TZ)
        eng2, sd2, _sent2, poweroffs2 = _mk_corrupt_env(
            boot_at=t_boot_am, shutdown_on=True, report_before=True, morning_done=True,
        )
        v_1000 = shutdown.decide(eng2, t_1000)
        did_1000 = shutdown.execute_tick(eng2, t_1000)
        check("10:00 损坏 state.db fail-closed 拒关机且 0 崩溃",
              (v_1000.go, did_1000, len(poweroffs2)), (False, False, 0))
        check("10:00 fail-closed Verdict.reason 过 texts.plain()", texts.plain(v_1000.reason), [])

        # 额外撞击：就算强行绕过 hardlock，正常支路 + debug/alarm-hold/take_skip/report_before_shutdown 全部 fail-closed 0 崩溃
        with mock.patch.object(hardlock, "active", lambda *_a, **_k: False):
            v_norm = shutdown.decide(eng2, t_1000)
            did_norm = shutdown.execute_tick(eng2, t_1000)
        check("绕过 hardlock 后正常支路仍 fail-closed 拒关机且 0 崩溃",
              (v_norm.go, did_norm, len(poweroffs2), texts.plain(v_norm.reason)),
              (False, False, 0, []))
        # 直接验证 alarm-hold / debug / report_before_shutdown 副作用在坏库上全部 0 崩溃
        check("_handle_alarm_hold_side_effects 坏库 0 崩溃",
              shutdown._handle_alarm_hold_side_effects(eng2, t_1000), False)
        with mock.patch.object(shutdown, "decide", lambda *_a, **_k: shutdown.Verdict(False, "debug", "调试模式开着，这一次关机跳过")):
            check("shutdown.execute_tick(debug) 坏库 0 崩溃", shutdown.execute_tick(eng2, t_1000), False)
        with mock.patch.object(shutdown, "decide", lambda *_a, **_k: shutdown.Verdict(True, "go", "本轮已处理完毕")):
            check("shutdown.execute_tick(普通 go + report_before_shutdown) 坏库 fail-closed 拒关机且 0 崩溃",
                  (shutdown.execute_tick(eng2, t_1000), len(poweroffs2)), (False, 0))

        print("\n[4. 损坏 state.db：挂起事件 1075 取消关机时仍能干净进群推 1 句通知（0 崩溃）]")
        eng3, _sd3, sent3, _poweroffs3 = _mk_corrupt_env(
            boot_at=t_boot_am, shutdown_on=True, report_before=True, morning_done=True,
        )
        eng3._shutdown_issued = True
        eng3._shutdown_issued_at = datetime(2026, 11, 29, 9, 45, tzinfo=SERVER_TZ)
        xml_1075 = (
            '<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">'
            '<System><EventID>1075</EventID><TimeCreated SystemTime="2026-11-29T01:46:00.000Z"/></System>'
            '<EventData><Data Name="param1">PC</Data><Data Name="param2">PC\\User</Data></EventData></Event>'
        )
        with mock.patch.object(shutdown, "shutdown_event_xml", lambda *_a, **_k: [xml_1075]):
            did_1075 = shutdown.execute_tick(eng3, t_1000)
        check("损坏 state.db 下 1075 取消关机照常进群推 1 句且重置 _shutdown_issued（0 崩溃）",
              (did_1075, eng3._shutdown_issued, len(sent3), sent3[0][0] if sent3 else ""),
              (False, False, 1, texts.SHUTDOWN_CANCELLED))
        check("1075 推群标题与正文全部过 texts.plain()",
              (texts.plain(sent3[0][0]), texts.plain(sent3[0][1])), ([], []))

        print("\n[5. 损坏 state.db：班次无结果超时告警照常推 1 次（内存去重不刷屏、0 崩溃、过人话）]")
        eng4, _sd4, sent4, _poweroffs4 = _mk_corrupt_env(
            boot_at=t_boot_am, shutdown_on=False, report_before=False, morning_done=False,
        )
        t_overdue = datetime(2026, 11, 29, 13, 30, tzinfo=SERVER_TZ)
        shutdown.execute_tick(eng4, t_overdue)
        shutdown.execute_tick(eng4, t_overdue + timedelta(minutes=1))
        check("损坏 state.db 下班次超时告警准确推送 1 次且二轮内存去重不刷屏", len(sent4), 1)
        check("班次超时告警标题与正文全部过 texts.plain()",
              (texts.plain(sent4[0][0]), texts.plain(sent4[0][1])), ([], []))

        print("\n[6. 损坏 state.db：preupdate.should_run / engine.skip_failed 0 崩溃 ＋ 全部 ERROR 渲染过人话]")
        check("preupdate.should_run 坏库返回 True（0 崩溃）", preupdate.should_run(sd2, t_1000), True)
        rcpt_p = sd2 / modes._RECEIPTS
        rcpt_p.write_text("{corrupt-receipts", encoding="utf-8")
        modes._skip_receipt(sd2, "skip_today", False, "坏库跳过失败自检")
        check("engine.skip_failed 坏回执+坏库 0 崩溃且识别失败回执",
              engine_mod.skip_failed(sd2, "坏库跳过失败自检"), True)
        bad_plain = []
        for lg_name, msg in err_records:
            rendered = texts.format_fault_reason(msg)
            viol = texts.plain(rendered)
            if viol:
                bad_plain.append((lg_name, rendered, viol))
        check("全部损坏路径 ERROR 经 texts.format_fault_reason 渲染后 100% 过 texts.plain() == []",
              bad_plain, [])
        check("原损坏 state.db 字节纹丝未动（绝不按空覆写清盘）",
              (sd2 / statestore.DB_FILE).read_bytes(), b"CORRUPT-STATE-DB")
    finally:
        for name in loggers:
            logging.getLogger(name).removeHandler(cap)


def _part_kernel_lock_singleton_stress():
    """⑧ OS 内核非阻塞文件锁单实例并发压力闸门（8 线程×10 轮死 PID 零竞态、永不 unlink、人话文案）＋ LOW-1 WAL 备份保真。"""
    from ark_relay import __main__ as cli_main
    from ark_relay.core import statestore, texts
    from ark_relay.core.config import Config
    from ark_relay.core.statestore import StateStore

    print("[1. 预埋死 PID「99999999」＋ 8 线程 Barrier × 10 轮并发抢锁：每轮严格 1/8 胜出、relay.lock 绝不 unlink]")
    d_stress = tmpdir("singleton-kernel-stress-")
    cfg = Config(state_dir=d_stress)
    lock_file = d_stress / "relay.lock"
    lock_file.write_text("99999999\n", encoding="utf-8")
    initial_ino = lock_file.stat().st_ino
    my_pid = str(os.getpid())

    round_winners: list[int] = []
    ino_kept: list[bool] = []
    pid_written: list[bool] = []
    stderr_lines: list[str] = []

    for r_idx in range(10):
        # 每轮释放后故意回写死 PID，模拟上一次断电残留死 PID 文件后的多实例并发冷启
        if r_idx > 0:
            lock_file.write_text("99999999\n", encoding="utf-8")
        barrier = threading.Barrier(8)
        results: list[object | None] = [None] * 8
        buf_all = io.StringIO()
        with contextlib.redirect_stderr(buf_all):
            threads = []
            for tid in range(8):
                def _w(idx: int = tid, b=barrier, res=results) -> None:
                    b.wait(timeout=5)
                    res[idx] = cli_main._acquire_singleton(cfg)
                threads.append(threading.Thread(target=_w))
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10)
        stderr_lines.extend(ln.strip() for ln in buf_all.getvalue().splitlines() if ln.strip())

        winners = [x for x in results if x is not None]
        round_winners.append(len(winners))
        ino_kept.append(lock_file.is_file() and lock_file.stat().st_ino == initial_ino)
        pid_written.append(lock_file.read_text(encoding="utf-8").strip() == my_pid)
        for w in winners:
            # 交替测 .release() 与 .close() 两种释放入口，确认释放后下一轮可立刻重取
            if r_idx % 2 == 0:
                w.release()
            else:
                w.close()
        check(f"第 {r_idx + 1} 轮释放后 relay.lock 仍存在且未被 unlink", lock_file.is_file(), True)

    check("10 轮 × 8 线程死 PID 并发抢锁：每轮严格恰好 1 个胜出（0 竞态）", round_winners, [1] * 10)
    check("10 轮全程 relay.lock inode 恒定不变（绝不 unlink）", ino_kept, [True] * 10)
    check("10 轮胜出后死 PID 99999999 均被覆写为当前活 PID", pid_written, [True] * 10)

    print("\n[2. 重复启动 stderr 两条文案分支（有编号 / 无编号兜底）100% 过 texts.plain() == []]")
    h1 = cli_main._acquire_singleton(cfg)
    require("单测持锁成功", h1 is not None)
    try:
        buf_with_pid = io.StringIO()
        with contextlib.redirect_stderr(buf_with_pid):
            h2 = cli_main._acquire_singleton(cfg)
        msg_with_pid = buf_with_pid.getvalue().strip()
        check("有编号拒启文案正确且过 texts.plain()",
              (h2 is None, f"编号 {my_pid}" in msg_with_pid, texts.plain(msg_with_pid)),
              (True, True, []))

        buf_no_pid = io.StringIO()
        with mock.patch.object(cli_main, "_read_lock_pid", lambda _fd: 0), contextlib.redirect_stderr(buf_no_pid):
            h3 = cli_main._acquire_singleton(cfg)
        msg_no_pid = buf_no_pid.getvalue().strip()
        check("读不到编号时拒启文案正确且过 texts.plain()",
              (h3 is None, msg_no_pid == "✗ 已有中继在运行，本次不启动", texts.plain(msg_no_pid)),
              (True, True, []))
    finally:
        h1.release()
    # 释放后可立刻再次拿锁
    h4 = cli_main._acquire_singleton(cfg)
    check("release() 后可立即重新成功拿锁", h4 is not None, True)
    if h4 is not None:
        h4.release()
    bad_stderr = [(ln, texts.plain(ln)) for ln in stderr_lines if texts.plain(ln)]
    check("10 轮并发全部拒启 stderr 输出 100% 过 texts.plain()", bad_stderr, [])

    # 开源 filelock.FileLock 跨进程 SIGKILL 秒级接管验证（零 hand-rolled fcntl/msvcrt，且 preserve_lock_file=True 不 unlink）
    import signal
    import subprocess
    d_sigkill = tmpdir("singleton-sigkill-")
    cfg_sk = Config(state_dir=d_sigkill)
    lock_sk = d_sigkill / "relay.lock"
    child_py = (
        f"import sys, time; sys.path.insert(0, {str(_RELAY)!r}); "
        f"from pathlib import Path; from ark_relay.core.config import Config; "
        f"from ark_relay import __main__ as m; "
        f"h = m._acquire_singleton(Config(state_dir=Path({str(d_sigkill)!r}))); "
        f"assert h is not None; print('LOCKED', flush=True); time.sleep(60)"
    )
    child = subprocess.Popen([sys.executable, "-B", "-c", child_py], stdout=subprocess.PIPE, text=True)
    try:
        ready = child.stdout.readline().strip() if child.stdout else ""
        require("子进程成功持有 filelock 单实例锁", ready == "LOCKED")
        ino_sk = lock_sk.stat().st_ino
        buf_sk = io.StringIO()
        with contextlib.redirect_stderr(buf_sk):
            rejected = cli_main._acquire_singleton(cfg_sk)
        check("子进程存活期间父进程抢锁被 filelock 拒绝且提示子进程编号（过 texts.plain()）",
              (rejected is None, f"编号 {child.pid}" in buf_sk.getvalue(), texts.plain(buf_sk.getvalue().strip())),
              (True, True, []))
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        taken = cli_main._acquire_singleton(cfg_sk)
        try:
            check("子进程 SIGKILL 猝死后父进程立刻接管且 inode 恒定（零 unlink）",
                  (taken is not None, lock_sk.stat().st_ino == ino_sk,
                   lock_sk.read_text(encoding="utf-8").strip() == str(os.getpid())),
                  (True, True, True))
        finally:
            if taken is not None:
                taken.release()
        check("release() 后 relay.lock 仍保留且 inode 恒定",
              (lock_sk.is_file(), lock_sk.stat().st_ino == ino_sk), (True, True))
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
    main_src = (_RELAY / "ark_relay" / "__main__.py").read_text(encoding="utf-8")
    check("__main__.py 已彻底拔除手写 fcntl/msvcrt 与破坏 Windows 反斜杠的 python-dotenv，改用开源 filelock + Windows 安全 .env 解析",
          ("fcntl" in main_src, "msvcrt" in main_src, "from dotenv" in main_src,
           "from filelock import FileLock" in main_src, "def _parse_dotenv_text" in main_src),
          (False, False, False, True, True))

    print("\n[3. LOW-1 回归：_reconcile_mirror_json 备份包含未 checkpoint 的 -wal 提交页]")
    d_wal_src = tmpdir("reimport-wal-src-")
    StateStore(d_wal_src).set("versions", "code", "base-v1")
    d_wal_bak = tmpdir("reimport-wal-bak-")
    live_conn = sqlite3.connect(str(d_wal_src / statestore.DB_FILE), isolation_level=None)
    try:
        live_conn.execute("PRAGMA journal_mode=WAL")
        live_conn.execute("PRAGMA wal_autocheckpoint=0")
        live_conn.execute("BEGIN IMMEDIATE")
        live_conn.execute(
            "INSERT OR REPLACE INTO kv(section, key, value, updated_at) "
            "VALUES ('marks', 'alerted:2026-11-29', '[\"wal-only-alert\"]', '2026-11-29T00:00:00+08:00')"
        )
        live_conn.execute("COMMIT")
        shutil.copyfile(d_wal_src / statestore.DB_FILE, d_wal_bak / statestore.DB_FILE)
        shutil.copyfile(d_wal_src / (statestore.DB_FILE + "-wal"), d_wal_bak / (statestore.DB_FILE + "-wal"))
        shutil.copyfile(d_wal_src / statestore.FILE, d_wal_bak / statestore.FILE)
    finally:
        live_conn.close()
    # 写入一个比 state.db 更晚且内容不同的旧版 state.json 触发重迁
    json_p = d_wal_bak / statestore.FILE
    payload = json.loads(json_p.read_text(encoding="utf-8"))
    payload["versions"]["code"] = "v1-rollback"
    json_p.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    t_future = time.time() + 30.0
    os.utime(json_p, (t_future, t_future))
    statestore._SWEPT.discard(str(d_wal_bak))
    statestore._LAST_GOOD.pop(str(d_wal_bak / statestore.DB_FILE), None)
    s_merged = StateStore(d_wal_bak)
    baks = sorted(d_wal_bak.glob("state.db.pre-reimport-*.bak"))
    require("生成了 state.db.pre-reimport-*.bak 备份", bool(baks))
    bak_conn = sqlite3.connect(str(baks[-1]))
    try:
        row = bak_conn.execute(
            "SELECT value FROM kv WHERE section='marks' AND key='alerted:2026-11-29'"
        ).fetchone()
    finally:
        bak_conn.close()
    check("LOW-1：.pre-reimport-*.bak 独立包含原未 checkpoint 的 -wal 提交页",
          (row[0] if row else None, s_merged.get("marks", "alerted:2026-11-29")),
          ('["wal-only-alert"]', ["wal-only-alert"]))


def _check_base_failsafe_and_dotenv(statestore, StateStore, _block_json, real_write) -> None:
    """Finding #2（Claude N1/N2/N4b/N7）基线缺失/损坏/双故障/38bcf804 升级主库必胜 ＋ python-dotenv 回归。"""
    def _reopen_fresh(d: Path) -> StateStore:
        for cache in (statestore._DB_INITIALIZED, statestore._SWEPT):
            cache.discard(str(d / statestore.DB_FILE))
            cache.discard(str(d))
        statestore._LAST_GOOD.pop(str(d / statestore.DB_FILE), None)
        return StateStore(d)

    def _with_av_lock(fn):
        statestore.atomic_write_text = _block_json
        try:
            fn()
        finally:
            statestore.atomic_write_text = real_write

    # N1: 基线两行缺失 + 杀软锁盘滞后镜像 → 主库 True 保留，0 备份，镜像与基线对齐
    d_n1 = tmpdir("d31-n1-missing-base-")
    s_n1 = StateStore(d_n1)
    s_n1.set("modes", "skip_next_shutdown", False)
    _with_av_lock(lambda: s_n1.set("modes", "skip_next_shutdown", True))
    c_n1 = sqlite3.connect(str(d_n1 / statestore.DB_FILE))
    try:
        c_n1.execute("DELETE FROM meta WHERE k IN ('mirror_exported_json','mirror_exported_rev')")
        c_n1.commit()
    finally:
        c_n1.close()
    s_n1_re = _reopen_fresh(d_n1)
    check("N1 基线缺失 + 滞后镜像：主库 True 必胜、0 .bak、镜像自动补齐为 True",
          (s_n1_re.get("modes", "skip_next_shutdown", fresh=True),
           list(d_n1.glob("state.db.pre-reimport-*.bak")),
           json.loads((d_n1 / statestore.FILE).read_text(encoding="utf-8"))["modes"]["skip_next_shutdown"]),
          (True, [], True))

    # N2: 基线损坏为非法 JSON + 滞后镜像 → 主库 True 必胜，0 备份，基线自愈
    d_n2 = tmpdir("d31-n2-corrupt-base-")
    s_n2 = StateStore(d_n2)
    s_n2.set("modes", "skip_next_shutdown", False)
    _with_av_lock(lambda: s_n2.set("modes", "skip_next_shutdown", True))
    c_n2 = sqlite3.connect(str(d_n2 / statestore.DB_FILE))
    try:
        c_n2.execute("UPDATE meta SET v = '{坏的基线' WHERE k = 'mirror_exported_json'")
        c_n2.commit()
    finally:
        c_n2.close()
    s_n2_re = _reopen_fresh(d_n2)
    check("N2 基线损坏 + 滞后镜像：主库 True 必胜、0 .bak、镜像补齐为 True",
          (s_n2_re.get("modes", "skip_next_shutdown", fresh=True),
           list(d_n2.glob("state.db.pre-reimport-*.bak")),
           json.loads((d_n2 / statestore.FILE).read_text(encoding="utf-8"))["modes"]["skip_next_shutdown"]),
          (True, [], True))

    # N4b (P2): 基线写入失败一次 + 下一次写遇杀软锁盘 → 主库 False 必胜，0 备份
    d_n4b = tmpdir("d31-n4b-double-fault-")
    s_n4b = StateStore(d_n4b)
    s_n4b.set("modes", "skip_next_shutdown", False)
    orig_save_base = StateStore._save_mirror_baseline
    StateStore._save_mirror_baseline = lambda *a, **k: None
    try:
        s_n4b.set("modes", "skip_next_shutdown", True)
    finally:
        StateStore._save_mirror_baseline = orig_save_base
    _with_av_lock(lambda: s_n4b.set("modes", "skip_next_shutdown", False))
    s_n4b_re = _reopen_fresh(d_n4b)
    check("N4b 基线写失败 + 下次杀软锁盘：主库 False 必胜、0 .bak、镜像补齐为 False",
          (s_n4b_re.get("modes", "skip_next_shutdown", fresh=True),
           list(d_n4b.glob("state.db.pre-reimport-*.bak")),
           json.loads((d_n4b / statestore.FILE).read_text(encoding="utf-8"))["modes"]["skip_next_shutdown"]),
          (False, [], False))

    # N7: 模拟从 38bcf804（无 mirror_rev / 无基线）升级上来且升级前镜像被杀软锁住 → 主库 True 必胜并建立基线
    d_n7 = tmpdir("d31-n7-upgrade-38bcf804-")
    s_n7 = StateStore(d_n7)
    s_n7.set("modes", "skip_next_shutdown", False)
    s_n7.set("queues", "phone_seen", ["A"])
    _with_av_lock(lambda: (s_n7.set("modes", "skip_next_shutdown", True),
                           s_n7.set("queues", "phone_seen", ["A", "B-旧中继新收"])))
    c_n7 = sqlite3.connect(str(d_n7 / statestore.DB_FILE))
    try:
        c_n7.execute("DELETE FROM meta WHERE k IN ('mirror_rev','mirror_exported_json','mirror_exported_rev')")
        c_n7.commit()
    finally:
        c_n7.close()
    jp_n7 = d_n7 / statestore.FILE
    pl_n7 = json.loads(jp_n7.read_text(encoding="utf-8"))
    pl_n7.pop(statestore.MIRROR_REV_KEY, None)
    jp_n7.write_text(json.dumps(pl_n7, ensure_ascii=False, indent=1), encoding="utf-8")
    s_n7_re = _reopen_fresh(d_n7)
    check("N7 从 38bcf804 升级遇滞后镜像：主库 True 与 phone_seen 必胜、0 .bak 且补齐代次与镜像",
          (s_n7_re.get("modes", "skip_next_shutdown", fresh=True),
           s_n7_re.get("queues", "phone_seen", fresh=True),
           list(d_n7.glob("state.db.pre-reimport-*.bak")),
           json.loads(jp_n7.read_text(encoding="utf-8"))["modes"]["skip_next_shutdown"],
           isinstance(json.loads(jp_n7.read_text(encoding="utf-8")).get(statestore.MIRROR_REV_KEY), int)),
          (True, ["A", "B-旧中继新收"], [], True, True))

    # Finding #4: 部分缺失或分区类型非字典的 BASE（{} / {"modes":5} / {"modes":{}}）一律判非法 → 主库必胜、0 .bak
    for bad_base in ("{}", '{"modes": 5}', '{"modes": {}}'):
        d_b = tmpdir("d31-bad-base-schema-")
        s_b = StateStore(d_b)
        s_b.set("modes", "skip_next_shutdown", False)
        _with_av_lock(lambda _s=s_b: _s.set("modes", "skip_next_shutdown", True))
        c_b = sqlite3.connect(str(d_b / statestore.DB_FILE))
        try:
            c_b.execute("UPDATE meta SET v = ? WHERE k = 'mirror_exported_json'", (bad_base,))
            c_b.commit()
        finally:
            c_b.close()
        s_b_re = _reopen_fresh(d_b)
        check(f"坏基线 {bad_base} + 滞后镜像：主库 True 必胜、0 .bak、镜像补齐为 True",
              (s_b_re.get("modes", "skip_next_shutdown", fresh=True),
               list(d_b.glob("state.db.pre-reimport-*.bak")),
               json.loads((d_b / statestore.FILE).read_text(encoding="utf-8"))["modes"]["skip_next_shutdown"]),
              (True, [], True))

    # Finding #5: Windows 安全 .env 解析（BOM、CRLF、原样反斜杠、首条生效、零 ${VAR} 展开、拒绝 export、未闭合引号不吞下行）
    import importlib.util
    import pkg_layout
    from ark_relay import __main__ as cli_main_mod
    d_env = tmpdir("dotenv-win-parity-")
    env_p = d_env / ".env"
    env_p.write_bytes(
        b'\xef\xbb\xbf'
        b'ARK_DOTENV_BOM="ok#1"  # note\r\n'
        b'ARK_DOTENV_EMPTY=\r\n'
        b'ARK_DOTENV_PRE=from_file\r\n'
        b'ARK_TEST_AUTOMAS="D:\\tools\\AUTO-MAS"\r\n'
        b'ARK_TEST_STATE="C:\\ProgramData\\ark-relay\\new_state"\r\n'
        b'ARK_TEST_DUP=\xe7\xac\xac\xe4\xb8\x80\xe6\x9d\xa1\r\n'
        b'ARK_TEST_DUP=\xe7\xac\xac\xe4\xba\x8c\xe6\x9d\xa1\r\n'
        b'ARK_TEST_VAR=${HOME}/test\r\n'
        b'export ARK_TEST_EXP=bar\r\n'
        b'ARK_TEST_UNCLOSED="abc\r\n'
        b'ARK_TEST_AFTER_UNCLOSED="still_here"\r\n'
        b'ARK_TEST_MIX="a"b\r\n'
        b'ARK_STATE_DIR="C:\\ProgramData\\ark-relay\\new_state" # trailing\r\n'
        b'ARK_STATE_DIR="D:\\should_not_win"\r\n'
    )
    env_keys = (
        "ARK_DOTENV_BOM", "ARK_DOTENV_EMPTY", "ARK_DOTENV_PRE",
        "ARK_TEST_AUTOMAS", "ARK_TEST_STATE", "ARK_TEST_DUP",
        "ARK_TEST_VAR", "ARK_TEST_EXP", "export ARK_TEST_EXP",
        "ARK_TEST_UNCLOSED", "ARK_TEST_AFTER_UNCLOSED", "ARK_TEST_MIX",
        "ARK_STATE_DIR",
    )
    saved_env = {k: os.environ.get(k) for k in env_keys}
    for _k in env_keys:
        os.environ.pop(_k, None)
    os.environ["ARK_DOTENV_PRE"] = "from_env"
    try:
        cli_main_mod._load_dotenv(env_p)
        check("Windows 安全 .env 解析：BOM/CRLF/引号内#/空值跳过/既有环境优先/原样反斜杠/首条生效/零变量展开/拒绝 export/未闭合不吞下行",
              (os.environ.get("ARK_DOTENV_BOM"),
               os.environ.get("ARK_DOTENV_EMPTY"),
               os.environ.get("ARK_DOTENV_PRE"),
               os.environ.get("ARK_TEST_AUTOMAS"),
               os.environ.get("ARK_TEST_STATE"),
               os.environ.get("ARK_TEST_DUP"),
               os.environ.get("ARK_TEST_VAR"),
               os.environ.get("ARK_TEST_EXP"),
               os.environ.get("export ARK_TEST_EXP"),
               os.environ.get("ARK_TEST_UNCLOSED"),
               os.environ.get("ARK_TEST_AFTER_UNCLOSED"),
               os.environ.get("ARK_TEST_MIX")),
              ("ok#1", None, "from_env",
               r"D:\tools\AUTO-MAS",
               r"C:\ProgramData\ark-relay\new_state",
               "第一条",
               "${HOME}/test",
               None, None,
               "abc", "still_here", "a"))
        # 与 pkg_layout / pkg_deploy / ark_watchdog 同源一致性校验
        import ast as _ast
        import re as _re_env
        repo_root = _RELAY.parent
        sp_pd = importlib.util.spec_from_file_location("pkg_deploy_envchk", repo_root / "scripts/windows/pkg_deploy.py")
        pd_mod = importlib.util.module_from_spec(sp_pd)
        sp_pd.loader.exec_module(pd_mod)
        pd_mod.DATA = d_env
        wd_tree = _ast.parse((repo_root / "packaging/watchdog/ark_watchdog.py").read_text(encoding="utf-8"))
        wd_fn = next(n for n in wd_tree.body if isinstance(n, _ast.FunctionDef) and n.name == "_env")
        wd_ns = {"DATA": d_env, "os": os, "re": _re_env}
        exec(compile(_ast.Module(body=[wd_fn], type_ignores=[]), "ark_watchdog.py", "exec"), wd_ns)
        wd_env = wd_ns["_env"]
        check("主入口、pkg_layout、pkg_deploy、ark_watchdog 四端读同一份 .env 100% 一致",
              (os.environ.get("ARK_STATE_DIR"),
               pkg_layout._dotenv_value(env_p, "ARK_STATE_DIR"),
               str(pd_mod._state_dir()).replace("/", "\\").endswith(r"ProgramData\ark-relay\new_state"),
               wd_env("ARK_TEST_DUP"),
               wd_env("ARK_TEST_STATE"),
               wd_env("ARK_TEST_EXP")),
              (r"C:\ProgramData\ark-relay\new_state",
               r"C:\ProgramData\ark-relay\new_state",
               True,
               "第一条",
               r"C:\ProgramData\ark-relay\new_state",
               ""))
    finally:
        for _k, _v in saved_env.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v


def _part_claude_audit_regressions():
    """⑨ Claude 独立审校全 4 项回归：健康/坏库 08:30 GO_CUT 补发对照、machinechecks 显式年份、D-31 三方代次对账、原文人话零术语。"""
    from ark_relay.core import engine as engine_mod, statestore, texts
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.core.statestore import StateCorruptError, StateStore
    from ark_relay.features import handle, hardlock, machinechecks, shutdown

    print("[1. Finding #2 (R-NO-FEATURE-CUT): 健康库 08:30 GO_CUT 照常补发 1 次进度 ＋ 坏库 08:30 GO_CUT 0 崩溃软关机]")

    def _build_cut_env(*, corrupt_db: bool, has_ledger: bool):
        base = tmpdir("go-cut-report-")
        mas = base / "AUTO-MAS"
        (mas / "config").mkdir(parents=True)
        sd = base / "state"
        sd.mkdir()
        (mas / "config" / "QueueConfig.json").write_text(json.dumps({
            "instances": [{"uid": "qa"}],
            "qa": {
                "Info": {"Name": "早班", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                "SubConfigsInfo": {
                    "TimeSet": {"t": {"Info": {"Enabled": True, "Time": "09:00"}}},
                    "QueueItem": {"i": {"Info": {"ScriptId": "s1"}}},
                },
            },
        }), encoding="utf-8")
        (mas / "config" / "ScriptConfig.json").write_text(json.dumps({
            "instances": [{"uid": "s1"}],
            "s1": {
                "Info": {"Name": "MAA", "Path": r"D:\MAA"},
                "type": "MaaConfig",
                "SubConfigsInfo": {"UserData": {"u1": {"Info": {"Name": "ark"}}}},
            },
        }), encoding="utf-8")
        st = State(sd)
        if has_ledger:
            st.ledger_path("2026-11-29").write_text(json.dumps({
                "script": "MAA", "user": "ark", "run_id": "2026-11-29/ark/MAA-03-00-00",
                "started": datetime(2026, 11, 29, 3, 0, tzinfo=SERVER_TZ).isoformat(),
                "finished": datetime(2026, 11, 29, 3, 40, tzinfo=SERVER_TZ).isoformat(),
                "ok": True,
            }) + "\n", encoding="utf-8")
        if corrupt_db:
            db_p = sd / statestore.DB_FILE
            db_p.write_bytes(b"CORRUPT-STATE-DB-FOR-CUT")
            statestore._DB_INITIALIZED.discard(str(db_p))
            statestore._LAST_GOOD.pop(str(db_p), None)
        cfg = Config(
            history_dir=base / "hist", state_dir=sd, automas_dir=mas,
            shutdown_after_run=True, shutdown_min_uptime=600, report_before_shutdown=True,
        )
        offs: list[int] = []
        daily: list[bool] = []
        eng = engine_mod.Engine(
            cfg,
            source=types.SimpleNamespace(fetch=lambda _s: []),
            state=st,
            notifier=types.SimpleNamespace(send=lambda *a, **k: []),
        )
        t_boot = datetime(2026, 11, 28, 21, 20, tzinfo=SERVER_TZ)
        eng._pending_restored = True
        eng._handled_any = True
        eng._started_at = t_boot
        eng._boot_time = lambda _n=None: t_boot
        eng._scripts_running = lambda: False
        eng._power_off = lambda: (offs.append(1), True)[1]
        eng._abort_power_off = lambda: 0
        eng.send_daily_now = lambda mark=True, label="": (daily.append(mark), True)[1]
        return eng, offs, daily

    t_cut = datetime(2026, 11, 29, 8, 30, tzinfo=SERVER_TZ)
    # 1a. 健康库 + 硬锁 + 当日 03:00 有记录 -> 补发 1 次当前进度并软关机（与基线 7e2766c7 100% 一致）
    eng_ok, offs_ok, daily_ok = _build_cut_env(corrupt_db=False, has_ledger=True)
    with mock.patch.object(hardlock, "active", lambda *a, **k: True), \
            mock.patch("ark_relay.features.evidence.upload_daily_logs", lambda *a, **k: {"errors": []}):
        v_ok = shutdown.decide(eng_ok, t_cut)
        did_ok = shutdown.execute_tick(eng_ok, t_cut)
    check("健康库 08:30 GO_CUT：补发进度 1 次（mark=False）且软关机 1 次且记录 interim",
          (v_ok.code, did_ok, len(offs_ok), daily_ok, eng_ok.state.interim_sent("2026-11-29")),
          (hardlock.GO_CUT, True, 1, [False], True))

    # 1b. 对照组：健康库 + 当日无记录 -> 0 次补发 + 软关机 1 次
    eng_empty, offs_empty, daily_empty = _build_cut_env(corrupt_db=False, has_ledger=False)
    with mock.patch.object(hardlock, "active", lambda *a, **k: True), \
            mock.patch("ark_relay.features.evidence.upload_daily_logs", lambda *a, **k: {"errors": []}):
        did_empty = shutdown.execute_tick(eng_empty, t_cut)
    check("健康库 08:30 GO_CUT（当日无记录）：0 次补发且软关机 1 次",
          (did_empty, len(offs_empty), daily_empty), (True, 1, []))

    # 1c. 损坏库 + 08:30 GO_CUT -> 捕获 StateCorruptError 记错、0 崩溃且直接软关机 1 次
    eng_bad, offs_bad, daily_bad = _build_cut_env(corrupt_db=True, has_ledger=True)
    with mock.patch.object(hardlock, "active", lambda *a, **k: True), \
            mock.patch("ark_relay.features.evidence.upload_daily_logs", lambda *a, **k: {"errors": []}):
        v_bad = shutdown.decide(eng_bad, t_cut)
        did_bad = shutdown.execute_tick(eng_bad, t_cut)
    check("损坏库 08:30 GO_CUT：0 崩溃、跳过补发并直接软关机 1 次",
          (v_bad.code, did_bad, len(offs_bad), daily_bad), (hardlock.GO_CUT, True, 1, []))

    # 1d. ShutdownExecutionFSM 真状态机替代验证（彻底删除 ShutdownRunner、旧 _maybe_shutdown 壳与旧 6 个过程函数，engine 直调 execute_tick）
    from statemachine import StateMachine
    for old_proc in ("ShutdownRunner", "_maybe_shutdown", "_maybe_report_before_shutdown",
                     "_expire_debug_for_shutdown", "_prune_evidence_before_shutdown",
                     "_note_debug_skip", "_run_before_shutdown_hook", "_take_human_skip_if_armed"):
        check(f"旧过程式实现 {old_proc} 已随 ShutdownExecutionFSM 重构彻底拔除", hasattr(shutdown, old_proc), False)
    check("ShutdownExecutionFSM 继承 python-statemachine.StateMachine 且具备核心终态与拓扑通道",
          (issubclass(shutdown.ShutdownExecutionFSM, StateMachine),
           callable(getattr(shutdown, "execute_tick", None)),
           "shutdown.execute_tick(" in Path(engine_mod.__file__).read_text(encoding="utf-8")),
          (True, True, True))

    eng_throw, offs_throw, _ = _build_cut_env(corrupt_db=False, has_ledger=True)
    eng_throw.send_daily_now = lambda **_k: (_ for _ in ()).throw(StateCorruptError("mid-send corrupt"))
    check("send_daily_now 抛 StateCorruptError：普通关机 _pre_report(fail_open=False) fail-closed 返 False",
          shutdown.ShutdownExecutionFSM(eng_throw, t_cut)._pre_report(fail_open=False), False)
    check("send_daily_now 抛 StateCorruptError：GO_CUT _pre_report(fail_open=True) 记错后仍放行返 True",
          shutdown.ShutdownExecutionFSM(eng_throw, t_cut)._pre_report(fail_open=True), True)
    with mock.patch.object(hardlock, "active", lambda *a, **k: True), \
            mock.patch("ark_relay.features.evidence.upload_daily_logs", lambda *a, **k: {"errors": []}):
        fsm_throw = shutdown.ShutdownExecutionFSM.run_tick(eng_throw, t_cut)
    check("send_daily_now 抛 StateCorruptError：GO_CUT 经 cutting -> staging -> done 仍执行 _power_off",
          (fsm_throw.powered_off, fsm_throw.done.is_active, len(offs_throw)), (True, True, 1))

    # 1e. G3' 修复：GO_CUT 补发阶段抛 RuntimeError / OSError / TimeoutError / StateCorruptError 均打异常日志且首轮软关机
    for exc_cls in (RuntimeError, OSError, TimeoutError, StateCorruptError):
        eng_g3, offs_g3, _ = _build_cut_env(corrupt_db=False, has_ledger=True)
        eng_g3.send_daily_now = lambda _c=exc_cls, **_k: (_ for _ in ()).throw(_c("simulated send error"))
        g3_errs: list[tuple[str, bool]] = []

        class _ErrCap(logging.Handler):
            def emit(self, record):
                if record.levelno >= logging.ERROR:
                    g3_errs.append((record.getMessage(), record.exc_info is not None))

        ecap = _ErrCap()
        shutdown.log.addHandler(ecap)
        try:
            with mock.patch.object(hardlock, "active", lambda *a, **k: True), \
                    mock.patch("ark_relay.features.evidence.upload_daily_logs", lambda *a, **k: {"errors": []}):
                did_g3 = shutdown.execute_tick(eng_g3, t_cut)
        finally:
            shutdown.log.removeHandler(ecap)
        check(f"GO_CUT 补发抛 {exc_cls.__name__}：首轮软关机成功、记完整堆栈 ERROR 且文案过 texts.plain()",
              (did_g3, len(offs_g3), bool(g3_errs), all(has_tb for _, has_tb in g3_errs),
               [texts.plain(m) for m, _ in g3_errs]),
              (True, 1, True, True, [[] for _ in g3_errs]))

    print("\n[2. Finding #3: machinechecks._LINE 捕获显式年份 ＋ _day_of 不把 2025 同月日算进 2026]")
    now_yr = datetime(2026, 11, 29, 10, 30, tzinfo=SERVER_TZ)
    sample_log = (
        "2025-11-29 09:05:12 ERROR   ark.engine  去年同日的旧错\n"
        "2026-11-29 09:05:12 ERROR   ark.engine  今年今天的错\n"
        "11-29 09:05:12 ERROR   ark.engine  不带年份的今天的错\n"
        "2026-11-28 09:05:12 ERROR   ark.engine  昨天的错\n"
        "12-31 23:59:00 ERROR   ark.engine  不带年份去年跨年\n"
    )
    recs = machinechecks.records(sample_log)
    check("machinechecks.records 精确捕获 Rec.year（无年份为空串）",
          [(r.year, r.md, r.msg) for r in recs],
          [("2025", "11-29", "去年同日的旧错"),
           ("2026", "11-29", "今年今天的错"),
           ("", "11-29", "不带年份的今天的错"),
           ("2026", "11-28", "昨天的错"),
           ("", "12-31", "不带年份去年跨年")])
    check("machinechecks._day_of(rec, now) 严禁把 2025-11-29 算进 2026-11-29，无年份行仍正常推算",
          [(r.msg, machinechecks._day_of(r, now_yr)) for r in recs],
          [("去年同日的旧错", "2025-11-29"),
           ("今年今天的错", "2026-11-29"),
           ("不带年份的今天的错", "2026-11-29"),
           ("昨天的错", "2026-11-28"),
           ("不带年份去年跨年", "2025-12-31")])
    check("_day_of 支持 YYYY-MM-DD 直传与显式 year 参数",
          (machinechecks._day_of("2025-11-29", now_yr), machinechecks._day_of("11-29", now_yr, year="2025")),
          ("2025-11-29", "2025-11-29"))

    # 端到端验证 #59：去年 2025-11-29 的恢复告警只查 20251129 告警表，不串台查 20261129
    d_59 = tmpdir("mc59-year-")
    log_59 = d_59 / "relay.log"
    wmi_msg = "系统的程序启动通知断过，已经自己恢复"
    log_59.write_text(
        "2025-11-29 09:00:00 INFO    ark.service  服务模式启动\n"
        f"2025-11-29 09:05:12 WARNING ark.proc     {wmi_msg}\n"
        "diag: backend: winproc-snapshot ok\n"
        "2026-11-29 09:00:00 INFO    ark.service  服务模式启动\n",
        encoding="utf-8",
    )
    alerts_dir = d_59 / "alerts"
    alerts_dir.mkdir()
    # 只在 20261129 放一条告警，20251129 为空：若误算成 2026-11-29 会误判 PASS，正确应查 20251129 判 FAIL（没进群）
    (alerts_dir / "20261129.jsonl").write_text(
        json.dumps({"text": f"{wmi_msg} 09:05:12"}, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    machinechecks._SESSION.clear()
    r59_miss = machinechecks._wmi_recovered({"log_file": str(log_59), "state_dir": d_59, "now": now_yr})
    check("#59 去年 2025-11-29 日志不串台命中 20261129 告警表",
          (r59_miss.status if r59_miss else None, "没进群" in (r59_miss.evidence if r59_miss else "")),
          ("FAIL", True))
    (alerts_dir / "20251129.jsonl").write_text(
        json.dumps({"text": f"{wmi_msg} 09:05:12"}, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    machinechecks._SESSION.clear()
    r59_hit = machinechecks._wmi_recovered({"log_file": str(log_59), "state_dir": d_59, "now": now_yr})
    check("#59 去年 2025-11-29 日志精确命中 20251129 告警表判 PASS",
          r59_hit.status if r59_hit else None, "PASS")

    print("\n[3. Finding #1 (R-3STRIKE 换实现): 彻底拔除 mtime/sha256 启发式，验证三方代次对账全部边界]")
    for dead_sym in ("_reimport_newer_json_if_needed", "_last_mirror_hash", "_record_mirror_hash",
                     "_db_latest_mtime_ns", "_text_sha256"):
        check(f"旧启发式符号 {dead_sym} 已彻底删除", hasattr(statestore, dead_sym) or hasattr(StateStore, dead_sym), False)

    # 3a. 模拟旧版 7e2766c7 回退改写（保留原 _db_mirror_rev！）且 mtime 倒拨 1 小时 / 完全相同纳秒 mtime
    d_skew = tmpdir("d31-clock-skew-")
    s_sk = StateStore(d_skew)
    s_sk.set("queues", "phone_seen", ["A"])
    s_sk.set("marks", "alerted:2026-11-29", ["k1"])
    s_sk.set("modes", "skip_next_shutdown", False)
    json_sk = d_skew / statestore.FILE
    db_sk = d_skew / statestore.DB_FILE
    s0_snap = json_sk.read_text(encoding="utf-8")
    check("导出 state.json 携带正整数代次印章 _db_mirror_rev",
          isinstance(json.loads(s0_snap).get(statestore.MIRROR_REV_KEY), int)
          and json.loads(s0_snap)[statestore.MIRROR_REV_KEY] >= 3, True)

    # 升级态写入 S1，并在另开读连接压住 checkpoint 的情况下写入未合并 WAL
    s_sk.set("modes", "skip_next_shutdown", True)
    s_sk.set("queues", "phone_seen", ["A", "B"])
    s_sk.set("marks", "alerted:2026-11-29", ["k1", "k2"])
    # 模拟 7e2766c7：读 state.json（保留 _db_mirror_rev！）并把状态改回 S0 + 新增 C / k3，同时把 mtime 倒拨 1 小时
    legacy_edit = json.loads(json_sk.read_text(encoding="utf-8"))
    old_rev_kept = legacy_edit[statestore.MIRROR_REV_KEY]
    legacy_edit["modes"]["skip_next_shutdown"] = False
    legacy_edit["queues"]["phone_seen"] = ["A", "C-旧版新收"]
    legacy_edit["marks"]["alerted:2026-11-29"] = ["k1", "k3-旧版新报"]
    json_sk.write_text(json.dumps(legacy_edit, ensure_ascii=False, indent=1), encoding="utf-8")
    db_st = db_sk.stat()
    # 时钟倒拨 1 小时（mtime 严格小于 state.db）
    os.utime(json_sk, (db_st.st_atime - 3600, db_st.st_mtime - 3600))
    statestore._SWEPT.discard(str(d_skew))
    statestore._LAST_GOOD.pop(str(db_sk), None)
    s_after_skew = StateStore(d_skew)
    check("时钟倒拨 1 小时 ＋ 旧版保留 _db_mirror_rev：仍 100% 检出并安全合并",
          (s_after_skew.get("modes", "skip_next_shutdown"),
           s_after_skew.get("queues", "phone_seen"),
           s_after_skew.get("marks", "alerted:2026-11-29")),
          (False, ["A", "B", "C-旧版新收"], ["k1", "k2", "k3-旧版新报"]))
    new_rev = json.loads(json_sk.read_text(encoding="utf-8")).get(statestore.MIRROR_REV_KEY)
    check("重迁后代次印章 _db_mirror_rev 单调递增", isinstance(new_rev, int) and new_rev > old_rev_kept, True)

    # 3b. 同纳秒 mtime 改回早期历史快照 S0 -> 同样 100% 检出
    s_after_skew.set("modes", "skip_next_shutdown", True)
    json_sk.write_text(s0_snap, encoding="utf-8")
    db_st2 = db_sk.stat()
    os.utime(json_sk, ns=(db_st2.st_atime_ns, db_st2.st_mtime_ns))
    statestore._SWEPT.discard(str(d_skew))
    statestore._LAST_GOOD.pop(str(db_sk), None)
    s_after_same = StateStore(d_skew)
    check("相同纳秒 mtime 改回早期历史快照 S0：仍 100% 检出并并集保留去重表",
          (s_after_same.get("modes", "skip_next_shutdown"),
           s_after_same.get("queues", "phone_seen"),
           s_after_same.get("marks", "alerted:2026-11-29")),
          (False, ["A", "B", "C-旧版新收"], ["k1", "k2", "k3-旧版新报"]))
    bak_cnt = len(list(d_skew.glob("state.db.pre-reimport-*.bak")))
    # 正常重启（无论 mtime 前移还是后移）均 0 新增备份
    for delta in (0, 120, -120):
        cur_mt = db_sk.stat().st_mtime
        os.utime(json_sk, (cur_mt + delta, cur_mt + delta))
        statestore._SWEPT.discard(str(d_skew))
        _ = StateStore(d_skew)
    check("重迁后连续 3 次正常重启（同/前/后 mtime）：0 新增 .bak",
          len(list(d_skew.glob("state.db.pre-reimport-*.bak"))), bak_cnt)

    # 3c. AV 锁住 state.json 导致导出滞后（JSON == BASE != DB）：重启绝不拿滞后快照覆盖主库！
    d_stale = tmpdir("d31-stale-mirror-")
    s_st = StateStore(d_stale)
    s_st.set("versions", "code", "S0-exported")
    real_write = statestore.atomic_write_text

    def _block_json(path, text):
        if Path(path).name == statestore.FILE:
            exc = PermissionError(13, "av locked state.json")
            exc.winerror = 32
            raise exc
        return real_write(path, text)

    statestore.atomic_write_text = _block_json
    try:
        s_st.set("versions", "code", "S1-in-db-only")
        s_st.set("modes", "skip_next_shutdown", True)
    finally:
        statestore.atomic_write_text = real_write
    # 确认此时 state.json 停留在 S0，且故意把 state.json mtime 拨快 60 秒模拟时钟偏移
    check("杀软锁盘后 state.json 确实停留在滞后态 S0",
          json.loads((d_stale / statestore.FILE).read_text(encoding="utf-8"))["versions"]["code"], "S0-exported")
    os.utime(d_stale / statestore.FILE, (time.time() + 60, time.time() + 60))
    statestore._SWEPT.discard(str(d_stale))
    statestore._LAST_GOOD.pop(str(d_stale / statestore.DB_FILE), None)
    s_st2 = StateStore(d_stale)
    check("滞后镜像重启（JSON==BASE）：绝不回滚覆盖主库 S1，0 份 .bak 且自动把 state.json 补齐为 S1",
          (s_st2.get("versions", "code"),
           s_st2.get("modes", "skip_next_shutdown"),
           list(d_stale.glob("state.db.pre-reimport-*.bak")),
           json.loads((d_stale / statestore.FILE).read_text(encoding="utf-8"))["versions"]["code"]),
          ("S1-in-db-only", True, [], "S1-in-db-only"))

    # 3d. 未 checkpoint 的 -wal 提交页在时钟倒拨回退重迁时经在线 conn.backup() 完整保全进独立 .bak
    d_wal_sk = tmpdir("d31-wal-skew-")
    s_ws = StateStore(d_wal_sk)
    s_ws.set("modes", "skip_next_shutdown", False)
    s_ws.set("queues", "phone_seen", ["A"])
    ws_json = d_wal_sk / statestore.FILE
    ws_db = d_wal_sk / statestore.DB_FILE
    ws_s0 = ws_json.read_text(encoding="utf-8")
    # 开一个只读事务压住 SQLite checkpoint，让 S1 提交留在 -wal 里
    pin_conn = sqlite3.connect(str(ws_db), isolation_level=None)
    try:
        pin_conn.execute("BEGIN")
        pin_conn.execute("SELECT COUNT(*) FROM kv").fetchone()
        s_ws.set("modes", "skip_next_shutdown", True)
        s_ws.set("queues", "phone_seen", ["A", "B-in-wal"])
        wal_p = d_wal_sk / f"{statestore.DB_FILE}-wal"
        check("压住 checkpoint 后 S1 提交页留在非空 -wal 文件中", wal_p.is_file() and wal_p.stat().st_size > 0, True)
        # 模拟回退旧版写回 S0 + C 并把 mtime 倒拨 2 小时
        rb_ws = json.loads(ws_s0)
        rb_ws["queues"]["phone_seen"] = ["A", "C-rollback"]
        ws_json.write_text(json.dumps(rb_ws, ensure_ascii=False, indent=1), encoding="utf-8")
        os.utime(ws_json, (ws_db.stat().st_atime - 7200, ws_db.stat().st_mtime - 7200))
    finally:
        pin_conn.execute("ROLLBACK")
        pin_conn.close()
    statestore._SWEPT.discard(str(d_wal_sk))
    statestore._LAST_GOOD.pop(str(ws_db), None)
    s_ws_re = StateStore(d_wal_sk)
    ws_baks = sorted(d_wal_sk.glob("state.db.pre-reimport-*.bak"))
    require("时钟倒拨未合并 WAL 重迁产出独立 .pre-reimport-*.bak", bool(ws_baks))
    # 单独复制 .bak 到干净空目录（确保零 -wal）验证其中完好保存着 S1
    d_bak_iso = tmpdir("d31-bak-iso-")
    iso_bak = d_bak_iso / "isolated.db"
    shutil.copyfile(ws_baks[-1], iso_bak)
    bc = sqlite3.connect(str(iso_bak))
    try:
        bak_kv = {(r[0], r[1]): json.loads(r[2]) for r in bc.execute("SELECT section, key, value FROM kv")}
    finally:
        bc.close()
    check("孤立打开 .bak（零 -wal）读到 S1（skip_next_shutdown=True, B-in-wal），重迁后恢复 S0 且并集保留双边去重",
          (bak_kv.get(("modes", "skip_next_shutdown")),
           bak_kv.get(("queues", "phone_seen")),
           s_ws_re.get("modes", "skip_next_shutdown"),
           s_ws_re.get("queues", "phone_seen")),
          (True, ["A", "B-in-wal"], False, ["A", "B-in-wal", "C-rollback"]))

    # 3e. Finding #2 回归（Claude N1/N2/N4b/N7）＋ python-dotenv 回归
    _check_base_failsafe_and_dotenv(statestore, StateStore, _block_json, real_write)

    print("\n[4. 原文纯白话零术语（不经 format_fault_reason 过滤，原串直接过 texts.plain() == []）]")
    raw_logs: list[tuple[str, str]] = []

    class _RawCap(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                raw_logs.append((record.name, record.getMessage()))

    rcap = _RawCap()
    for lg_name in ("ark.handle", "ark.statestore", "ark.shutdown"):
        logging.getLogger(lg_name).addHandler(rcap)
    try:
        d_raw = tmpdir("raw-plain-")
        (d_raw / statestore.DB_FILE).write_bytes(b"BAD-DB")
        fake_eng = types.SimpleNamespace(state=types.SimpleNamespace(store=StateStore(d_raw)))
        handle._already_alerted(fake_eng, "2026-11-29", "k1")
        handle._mark_alerted(fake_eng, "2026-11-29", "k1")
        shutdown.ShutdownExecutionFSM(eng_bad, t_cut)._pre_report(fail_open=True)
        shutdown.ShutdownExecutionFSM(eng_bad, t_cut)._pre_report(fail_open=False)
        # 触发缺失基线 WARNING 与 _save_mirror_baseline 写失败 WARNING
        d_warn = tmpdir("raw-plain-base-warn-")
        s_w = StateStore(d_warn)
        s_w.set("modes", "skip_next_shutdown", False)
        statestore.atomic_write_text = _block_json
        try:
            s_w.set("modes", "skip_next_shutdown", True)
        finally:
            statestore.atomic_write_text = real_write
        c_w = sqlite3.connect(str(d_warn / statestore.DB_FILE))
        try:
            c_w.execute("DELETE FROM meta WHERE k IN ('mirror_exported_json','mirror_exported_rev')")
            c_w.commit()
        finally:
            c_w.close()
        statestore._SWEPT.discard(str(d_warn))
        statestore._LAST_GOOD.pop(str(d_warn / statestore.DB_FILE), None)
        StateStore(d_warn)
        # 触发 _save_mirror_baseline 写失败 WARNING（非静默 debug）
        class _FailConn:
            def execute(self, *_a, **_k):
                raise sqlite3.OperationalError("database is locked")
        s_w._save_mirror_baseline(_FailConn(), 1, {sec: {} for sec in statestore.SECTIONS})
        # 触发 _reconcile_mirror_json 在线备份失败分支的原始 WARNING
        d_fb = tmpdir("raw-plain-fb-")
        StateStore(d_fb).set("versions", "code", "v1")
        jp_fb = d_fb / statestore.FILE
        pl_fb = json.loads(jp_fb.read_text(encoding="utf-8"))
        pl_fb["versions"]["code"] = "v0-edit"
        jp_fb.write_text(json.dumps(pl_fb, ensure_ascii=False, indent=1), encoding="utf-8")
        statestore._SWEPT.discard(str(d_fb))
        orig_connect = sqlite3.connect

        def _fail_bak_connect(target, *a, **k):
            if ".pre-reimport-" in str(target):
                raise sqlite3.OperationalError("simulated backup fail")
            return orig_connect(target, *a, **k)

        with mock.patch.object(statestore.sqlite3, "connect", side_effect=_fail_bak_connect):
            StateStore(d_fb)
    finally:
        for lg_name in ("ark.handle", "ark.statestore", "ark.shutdown"):
            logging.getLogger(lg_name).removeHandler(rcap)

    # 去掉异常细节括号内容后检查本轮新增/修正日志模板原文（不含 WAL / 进程 等术语）
    import re as _re
    bad_raw = []
    for lg_name, msg in raw_logs:
        if lg_name == "ark.statestore" and ("已损坏" in msg or "处于损坏状态" in msg) and "基线" not in msg:
            continue
        tmpl = msg.split("（", 1)[0] + ("）" + msg.split("）", 1)[1] if "）" in msg else "")
        tmpl_clean = _re.sub(r"state\.db[^\s]*|state\.json[^\s]*", "状态文件", tmpl)
        viol = texts.plain(tmpl_clean)
        if viol:
            bad_raw.append((lg_name, msg, viol))
    check("handle / statestore / shutdown 新增与修正日志原文全部过 texts.plain() == []（无 WAL / 进程）",
          bad_raw, [])
    check("已实测捕获到 handle 与 statestore 的目标日志（含基线缺失与写失败 WARNING）",
          (any("改查本程序内存去重表" in m for _, m in raw_logs),
           any("已改记本程序内存去重表" in m for _, m in raw_logs),
           any("附带状态库日志副文件" in m for _, m in raw_logs),
           any("状态镜像基线缺失或已损坏" in m for _, m in raw_logs),
           any("记录状态镜像基线失败" in m for _, m in raw_logs)),
          (True, True, True, True, True))


def _part_evidence_import_error_shutdown():
    """⑩ evidence 模块导入失败（ImportError）绝不阻塞 08:30 GO_CUT 或正常关机（on_enter_staging import 在 try 内）。"""
    import ark_relay.features as feats_pkg
    from ark_relay.core import engine as engine_mod
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import hardlock, shutdown

    def _build_env(*, boot_at: datetime, ledger_entry: dict, mark_report: bool = False):
        base = tmpdir("evidence-import-err-")
        mas = base / "AUTO-MAS"
        (mas / "config").mkdir(parents=True)
        sd = base / "state"
        sd.mkdir()
        (mas / "config" / "QueueConfig.json").write_text(json.dumps({
            "instances": [{"uid": "qa"}],
            "qa": {
                "Info": {"Name": "早班", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                "SubConfigsInfo": {
                    "TimeSet": {"t": {"Info": {"Enabled": True, "Time": "09:00"}}},
                    "QueueItem": {"i": {"Info": {"ScriptId": "s1"}}},
                },
            },
        }), encoding="utf-8")
        (mas / "config" / "ScriptConfig.json").write_text(json.dumps({
            "instances": [{"uid": "s1"}],
            "s1": {
                "Info": {"Name": "MAA", "Path": r"D:\MAA"},
                "type": "MaaConfig",
                "SubConfigsInfo": {"UserData": {"u1": {"Info": {"Name": "ark"}}}},
            },
        }), encoding="utf-8")
        st = State(sd)
        st.ledger_path("2026-11-29").write_text(json.dumps(ledger_entry) + "\n", encoding="utf-8")
        if mark_report:
            st.mark_report_sent("2026-11-29")
        cfg = Config(
            history_dir=base / "hist", state_dir=sd, automas_dir=mas,
            shutdown_after_run=True, shutdown_min_uptime=600, report_before_shutdown=True,
        )
        offs: list[int] = []
        eng = engine_mod.Engine(
            cfg,
            source=types.SimpleNamespace(fetch=lambda _s: []),
            state=st,
            notifier=types.SimpleNamespace(send=lambda *a, **k: []),
        )
        eng._pending_restored = True
        eng._handled_any = True
        eng._started_at = boot_at
        eng._boot_time = lambda _n=None: boot_at
        eng._scripts_running = lambda: False
        eng._power_off = lambda: (offs.append(1), True)[1]
        eng._abort_power_off = lambda: 0
        eng.send_daily_now = lambda mark=True, label="": True
        return eng, offs

    def _run_with_broken_evidence(fn):
        warns: list[str] = []

        class _WarnCap(logging.Handler):
            def emit(self, record):
                if record.levelno == logging.WARNING:
                    warns.append(record.getMessage())

        wcap = _WarnCap()
        had_attr = hasattr(feats_pkg, "evidence")
        saved_attr = getattr(feats_pkg, "evidence", None)
        if had_attr:
            delattr(feats_pkg, "evidence")
        shutdown.log.addHandler(wcap)
        try:
            with mock.patch.dict(sys.modules, {"ark_relay.features.evidence": None}), \
                    mock.patch("ark_relay.features.collect_retry.maybe_run", lambda *a, **k: False):
                return fn(), warns
        finally:
            shutdown.log.removeHandler(wcap)
            if had_attr:
                feats_pkg.evidence = saved_attr

    print("[1. 08:30 GO_CUT：sys.modules['ark_relay.features.evidence']=None（ImportError）仍调用 _power_off]")
    t_cut = datetime(2026, 11, 29, 8, 30, tzinfo=SERVER_TZ)
    eng_cut, offs_cut = _build_env(
        boot_at=datetime(2026, 11, 28, 21, 20, tzinfo=SERVER_TZ),
        ledger_entry={
            "script": "MAA", "user": "ark", "run_id": "2026-11-29/ark/MAA-03-00-00",
            "started": datetime(2026, 11, 29, 3, 0, tzinfo=SERVER_TZ).isoformat(),
            "finished": datetime(2026, 11, 29, 3, 40, tzinfo=SERVER_TZ).isoformat(),
            "ok": True,
        },
    )
    with mock.patch.object(hardlock, "active", lambda *a, **k: True):
        v_cut = shutdown.decide(eng_cut, t_cut)
        did_cut, warns_cut = _run_with_broken_evidence(lambda: shutdown.execute_tick(eng_cut, t_cut))
    check("evidence 导入失败（ImportError）：08:30 GO_CUT 仍调用 _power_off 并记 WARNING",
          (v_cut.code, did_cut, len(offs_cut),
           any("关机前证据上传失败：" in m and "ModuleNotFoundError" in m for m in warns_cut)),
          (hardlock.GO_CUT, True, 1, True))

    print("\n[2. 正常早班结束：sys.modules['ark_relay.features.evidence']=None（ImportError）同样调用 _power_off]")
    t_norm = datetime(2026, 11, 29, 9, 35, tzinfo=SERVER_TZ)
    eng_norm, offs_norm = _build_env(
        boot_at=datetime(2026, 11, 29, 8, 45, tzinfo=SERVER_TZ),
        ledger_entry={
            "script": "MAA", "user": "ark", "run_id": "2026-11-29/ark/MAA-09-00-00",
            "started": datetime(2026, 11, 29, 9, 0, tzinfo=SERVER_TZ).isoformat(),
            "finished": datetime(2026, 11, 29, 9, 20, tzinfo=SERVER_TZ).isoformat(),
            "ok": True,
        },
        mark_report=True,
    )
    with mock.patch.object(hardlock, "active", lambda *a, **k: False):
        v_norm = shutdown.decide(eng_norm, t_norm)
        did_norm, warns_norm = _run_with_broken_evidence(lambda: shutdown.execute_tick(eng_norm, t_norm))
    check("evidence 导入失败（ImportError）：正常关机仍调用 _power_off 并记 WARNING",
          (v_norm.code, did_norm, len(offs_norm),
           any("关机前证据上传失败：" in m and "ModuleNotFoundError" in m for m in warns_norm)),
          ("go", True, 1, True))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_wal_concurrency_and_migration,
        _part_fail_closed_corruption,
        _part_shutdown_fsm_16_priority_truth_table,
        _part_runwatch_liveness_and_hardcap,
        _part_cross_year_iso_timestamps,
        _part_prune_evidence_dir,
        _part_d1_signoff_regressions,
        _part_corrupt_db_engine_shutdown_lifecycle,
        _part_kernel_lock_singleton_stress,
        _part_claude_audit_regressions,
        _part_evidence_import_error_shutdown,
    ]))
