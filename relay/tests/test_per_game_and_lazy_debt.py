"""按单游戏/单队列粒度改配与清扫旧设计一刀切毛病的回归测试（12-09）。"""
from __future__ import annotations

# ruff: noqa: E402, PLC0415
import http.server
import json
import logging
import os
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, run_parts, tmpdir

RELAY = Path(__file__).resolve().parents[1]
ROOT = RELAY.parent
sys.path.insert(0, str(RELAY))

from ark_relay.core import config, engine as engmod, texts, winproc
from ark_relay.core.config import Config, RunRecord, SERVER_TZ
from ark_relay.core.ledger import State
from ark_relay.features import activity, commands as C, echofarm, essence, gameupdate, handle, modes, phone, selfupdate_idle as si


class _Notes:
    def __init__(self):
        self.sent = []

    def send(self, title, body, *, alert=False):
        self.sent.append((title, body, alert))
        return []


class _FakeHb:
    def cos_beat(self):
        pass

    def watch(self):
        pass


def _snap_morning(maa_st: str, okww_st: str, maaend_st: str, *, mode: str = "AutoProxy", qname: str = "早班") -> dict:
    """真实 Win11 早班 runtime-snapshot 结构（2026-12-09 09:12/09:13 CST 实录同构）。"""
    return {
        "tasks": [{
            "mode": mode,
            "task": {
                "info": {"name": qname, "mode": mode, "status": "running", "trigger": "timed"},
                "scripts": {
                    "order": [{"uid": "u-maa"}, {"uid": "u-okww"}, {"uid": "u-ef"}],
                    "data": {
                        "u-maa": {"info": {"script_type": "MAA", "name": "MAA", "status": maa_st}},
                        "u-okww": {"info": {"script_type": "Okww", "name": "OK-WW", "status": okww_st}},
                        "u-ef": {"info": {"script_type": "MaaEnd", "name": "MaaEnd", "status": maaend_st}},
                    },
                },
            },
        }]
    }


def _part_per_game_phone_queue():
    """真实早班回放：MAA 在跑时改鸣潮/终末地/晚班立即生效，不撞车且零跨游戏队头阻塞；MAA 跑完立即排空 MAA 队列。"""
    sd = tmpdir()
    cfg = Config()
    cfg.state_dir = sd
    eng = engmod.Engine(cfg, source=types.SimpleNamespace(fetch=lambda s: []), state=State(sd), notifier=_Notes())
    snap_box = [_snap_morning("运行", "等待", "等待")]
    proc_alive = [set()]  # set of active exe names
    okww_alive = [False]

    def fake_any_running(procs):
        hit = [p for p in procs if p in proc_alive[0]]
        return (winproc.ProcState.ALIVE, hit) if hit else (winproc.ProcState.GONE, [])

    applied: list[tuple[str, dict]] = []
    locked_once = [False]

    def fake_apply(body):
        if locked_once[0]:
            locked_once[0] = False
            return False, "调度程序没有接受这次修改：RuntimeError: 脚本 c5e96ddc 正在运行, 无法更新配置项"
        applied.append((body["action"], dict(body)))
        return True, f"已改 {body['action']}"

    pushed: list[str] = []
    notes = _Notes()
    pusher = phone.StatePusher(lambda w: pushed.append(w) or True)

    with mock.patch.object(config, "IS_WINDOWS", True), \
         mock.patch.object(engmod, "_automas_snapshot", lambda: snap_box[0]), \
         mock.patch.object(winproc, "any_running", fake_any_running), \
         mock.patch.object(engmod, "_okww_up", lambda: okww_alive[0]), \
         mock.patch.object(C, "apply_command", fake_apply):
        cmd_fn = phone._make_phone_cmd(eng, notes, logging.getLogger("ark.test_pg"), _FakeHb(), pusher, sd)

        # 1. MAA 正在跑，OK-WW 与 MaaEnd 处于「等待」：
        #    target_busy 必须只判 MAA 忙、鸣潮/终末地/晚班全闲！
        check("早班 MAA 运行中时单游戏/单队列判忙精确度",
              (eng.target_busy(("script", "MAA")),
               eng.target_busy(("script", "OK-WW")),
               eng.target_busy(("script", "MaaEnd")),
               eng.target_busy(("queue", "早班")),
               eng.target_busy(("queue", "晚班"))),
              (True, False, False, True, False))

        # 2. 用户 10:07 原场景：MAA 运行中改鸣潮刷「无音区」→ 必须立即执行，绝不排队！
        now_ts = int(time.time())
        cmd_fn({"action": "set_master", "game": "OK-WW", "path": "DailyTask.json/Which to Farm",
                "value": "Tacet Suppression", "confirmed": True,
                "_meta": {"sent": now_ts, "cmd_id": "c-wuwa-1"}})
        check("MAA 运行中改鸣潮立刻落盘不排队",
              ([a for a, _ in applied], len(phone.CmdQueue(sd)), [r.get("queued", False) for r in modes.receipts(sd)]),
              (["set_master"], 0, [False]))

        # 3. 接着改 MAA 关卡 → MAA 正在跑，应入队且回执明确写「等明日方舟跑完执行」
        applied.clear()
        cmd_fn({"action": "set_stage", "value": "1-7", "confirmed": True,
                "_meta": {"sent": now_ts + 1, "cmd_id": "c-maa-1"}})
        q_rcpt = modes.receipts(sd)[-1]
        check("MAA 运行中改方舟关卡入队并标注等明日方舟",
              (applied, len(phone.CmdQueue(sd)), q_rcpt.get("queued"), q_rcpt.get("text")),
              ([], 1, True, "排队中，等明日方舟跑完执行"))

        # 4. 关键：MAA 指令已在队头排队，此时再改终末地等待秒数与跳过晚班 → 绝不被 MAA 队头阻塞，立刻生效！
        cmd_fn({"action": "set_wait_time", "value": 120, "confirmed": True,
                "_meta": {"sent": now_ts + 2, "cmd_id": "c-ef-1"}})
        cmd_fn({"action": "skip_today", "queue": "晚班",
                "_meta": {"sent": now_ts + 3, "cmd_id": "c-skip-1"}})
        check("MAA 排队中不阻塞终末地与晚班跳过（零跨游戏队头阻塞）",
              ([a for a, _ in applied], len(phone.CmdQueue(sd))),
              (["set_wait_time", "skip_today"], 1))

        # 5. MAA 跑完、OK-WW 开始跑（09:13 实况）：drain() 立刻排空 MAA 的排队指令，绝不等整班跑完！
        snap_box[0] = _snap_morning("完成", "运行", "等待")
        applied.clear()
        drained_1 = cmd_fn.drain()
        check("MAA 刚跑完（OK-WW 在跑）立刻排空 MAA 排队改配",
              (drained_1, [a for a, _ in applied], len(phone.CmdQueue(sd))),
              (1, ["set_stage"], 0))

        # 6. OK-WW 正在跑时连发两条鸣潮改配 → 保序入队；再发一条 MAA 改配 → 立刻执行
        applied.clear()
        cmd_fn({"action": "set_master", "game": "OK-WW", "path": "DailyTask.json/Which to Farm",
                "value": "Tacet Suppression", "confirmed": True, "_meta": {"sent": now_ts + 4, "cmd_id": "c-ww-a"}})
        cmd_fn({"action": "weekly_boss", "index": 3, "_meta": {"sent": now_ts + 5, "cmd_id": "c-ww-b"}})
        cmd_fn({"action": "set_medicine", "value": 2, "confirmed": True, "_meta": {"sent": now_ts + 6, "cmd_id": "c-maa-2"}})
        check("OK-WW 在跑时鸣潮两条保序入队、已跑完的 MAA 改配立刻生效",
              ([a for a, _ in applied], len(phone.CmdQueue(sd)), modes.receipts(sd)[-2].get("text")),
              (["set_medicine"], 2, "排队中，等鸣潮跑完执行"))

        # 7. OK-WW 跑完、MaaEnd 开始跑：drain() 立刻按 FIFO 顺序执行两条鸣潮指令，不等 MaaEnd 结束！
        snap_box[0] = _snap_morning("完成", "完成", "运行")
        applied.clear()
        drained_2 = cmd_fn.drain()
        check("OK-WW 跑完（MaaEnd 在跑）立刻按 FIFO 排空两条鸣潮指令",
              (drained_2, [a for a, _ in applied], len(phone.CmdQueue(sd))),
              (2, ["set_master", "weekly_boss"], 0))

        # 8. 毫秒级 TOCTOU 边界竞态：刚判空闲但发 API 时 AUTO-MAS 恰好锁定脚本 → 无缝转排队而非报错进群
        applied.clear()
        notes.sent.clear()
        locked_once[0] = True
        cmd_fn({"action": "set_stage", "value": "DS-2", "confirmed": True,
                "_meta": {"sent": now_ts + 7, "cmd_id": "c-race-1"}})
        check("并发边界撞锁自动转排队不误报群错",
              (notes.sent, len(phone.CmdQueue(sd)), modes.receipts(sd)[-1].get("queued")),
              ([], 1, True))
        # 清掉队列后测独立进程：snapshot 空但 OK-WW 刷声骸进程在跑 → 必须拦鸣潮不拦方舟
        cmd_fn.drain()
        snap_box[0] = {"tasks": []}
        okww_alive[0] = True
        check("独立 OK-WW 刷声骸时仅拦鸣潮、放行方舟与终末地",
              (eng.target_busy(("script", "OK-WW")),
               eng.target_busy(("script", "MAA")),
               eng.target_busy(("script", "MaaEnd"))),
              (True, False, False))

        # 9. ScriptConfig 打开仅拦对应脚本，不影响 _script_unfinished 判别其他游戏
        snap_sc = {"tasks": [{"mode": "ScriptConfig", "task": {
            "info": {"name": "设置脚本", "mode": "ScriptConfig", "status": "running"},
            "scripts": {"order": [{"uid": "s1"}], "data": {"s1": {"info": {"script_type": "Okww", "name": "OK-WW", "status": "运行"}}}},
        }}]}
        check("ScriptConfig 仅拦目标脚本且不误导 _script_unfinished",
              (engmod._script_actively_running(snap_sc, "OK-WW"),
               engmod._script_actively_running(snap_sc, "MAA"),
               engmod._script_unfinished(snap_sc, "MAA")),
              (True, False, False))


def _part_modes_missed_selfupdate_and_pending():
    """验证跨队列跳过/调试到期、独立 OK-WW 不压晚班漏跑、开机补做不饿死、双模式 _pending 防覆写与队列后更新按游戏记。"""
    sd = tmpdir()
    cfg = Config()
    cfg.state_dir = sd
    notes = _Notes()
    eng = engmod.Engine(cfg, source=types.SimpleNamespace(fetch=lambda s: []), state=State(sd), notifier=notes)

    # 1. _observe_modes: 即使脚本在跑，debug_mode 到期清理照常执行
    past = (datetime.now(tz=SERVER_TZ) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
    eng.state.store.set("modes", "debug_until", past)
    eng._scripts_running = lambda: True
    eng._observe_modes()
    check("脚本运行中调试模式到期仍正常释放", modes.debug_active(sd), False)

    # 2. selfupdate_idle: 离下一班 <30 分钟 / 留机锁 / 别的游戏在跑时，OK-WW 补丁不被饿死
    si._deferred.clear()
    ran: list[str] = []
    eng_s = types.SimpleNamespace(
        cfg=types.SimpleNamespace(state_dir=sd, automas_dir=None),
        _scripts_running=lambda: True,
        _shutdown_issued=False,
        target_busy=lambda sc: sc == ("script", "MaaEnd"),
    )
    si.defer("OK-WW 补丁", lambda: ran.append("okww"), scope=("script", "OK-WW"))
    si.defer("终末地开游戏方式", lambda: ran.append("ef"), scope=("script", "MaaEnd"))
    si._drain_deferred(eng_s, datetime(2026, 12, 9, 8, 50, tzinfo=SERVER_TZ))
    check("MaaEnd 在跑且距早班<30分时 OK-WW 补丁立刻执行、终末地继续等",
          (ran, [n for n, _ in si._deferred]), (["okww"], ["终末地开游戏方式"]))
    si._deferred.clear()

    # 3. _pending 双模式不覆写：MAA 剿灭失败 + MAA 日常失败同时保留且重启恢复不丢
    t0 = datetime(2026, 12, 9, 9, 1, tzinfo=SERVER_TZ)
    r_ann = RunRecord(run_id="r-ann", script="MAA", user="arknights", ok=False, started=t0,
                      finished=t0 + timedelta(minutes=2), failed_tasks=["剿灭作战"],
                      raw={"task_info": "剿灭作战", "annihilation": True})
    r_day = RunRecord(run_id="r-day", script="MAA", user="arknights", ok=False, started=t0 + timedelta(minutes=3),
                      finished=t0 + timedelta(minutes=5), failed_tasks=["理智作战"],
                      raw={"task_info": "理智作战"})
    with mock.patch.object(handle, "_archive_evidence", lambda *a: None), \
         mock.patch.object(handle, "_ship_evidence", lambda *a: ""):
        handle._hold_for_retry(eng, r_ann, ("MAA", "arknights"))
        handle._hold_for_retry(eng, r_day, ("MAA", "arknights"))
    ids_held = sorted(r.run_id for r in eng._pending.values())
    eng2 = engmod.Engine(cfg, source=types.SimpleNamespace(fetch=lambda s: []), state=State(sd), notifier=_Notes())
    eng2._restore_pending()
    ids_restored = sorted(r.run_id for r in eng2._pending.values())
    check("MAA 剿灭失败不被后续日常失败覆写且持久化恢复完整",
          (ids_held, ids_restored), (["r-ann", "r-day"], ["r-ann", "r-day"]))

    # 4. _maybe_deferred_update: 一款游戏更新后不封杀当天第二款，且断电前/调试模式拦截
    eng_u = engmod.Engine(cfg, source=types.SimpleNamespace(fetch=lambda s: []), state=State(sd), notifier=_Notes())
    eng_u._scripts_running = lambda: False
    eng_u._unfinished_queues = lambda n, e: []
    eng_u.state.read_ledger = lambda d: [{"script": "MAA"}]
    ran_gu: list[list[str]] = []
    pend_box = [["终末地"]]

    def fake_run_deferred(c, now=None, dispatch=None):
        ran_gu.append(list(pend_box[0]))
        return [], [], []

    with mock.patch.object(gameupdate, "pending", lambda sd_: list(pend_box[0])), \
         mock.patch.object(gameupdate, "skips", lambda sd_: []), \
         mock.patch.object(gameupdate, "run_deferred", fake_run_deferred), \
         mock.patch.object(modes, "debug_active", lambda sd_, now=None: False):
        eng_u._maybe_deferred_update()
        if eng_u._gu_thread:
            eng_u._gu_thread.join(timeout=3)
        pend_box[0] = ["明日方舟"]
        eng_u._maybe_deferred_update()
        if eng_u._gu_thread:
            eng_u._gu_thread.join(timeout=3)
    check("队列后更新按游戏粒度计数不跨游戏封杀", ran_gu, [["终末地"], ["明日方舟"]])

    # 4b. #284: _maybe_deferred_update 在班次未开跑前或非维护补跑待跑时不抢跑堵死补跑
    sd_w = tmpdir()
    eng_w = engmod.Engine(Config(state_dir=sd_w), source=types.SimpleNamespace(fetch=lambda s: []), state=State(sd_w), notifier=_Notes())
    eng_w._scripts_running = lambda: False
    eng_w._unfinished_queues = lambda n, e: []
    eng_w.state.read_ledger = lambda d: [{"script": "MAA"}]
    ran_w: list[str] = []
    t_now = datetime(2026, 12, 22, 8, 48, tzinfo=SERVER_TZ)
    with mock.patch.object(gameupdate, "pending", lambda _s: {"鸣潮": "维护"}), \
         mock.patch.object(gameupdate, "skips", lambda _s: [{"script": "OK-WW"}]), \
         mock.patch.object(gameupdate, "run_deferred", lambda *a, **k: (ran_w.append("ran"), ([], [], []))[1]), \
         mock.patch.object(modes, "debug_active", lambda _s, now=None: False), \
         mock.patch.object(engmod, "datetime", types.SimpleNamespace(now=lambda tz=None: t_now)), \
         mock.patch.object(engmod.plan, "recent_due_queues", lambda *a, **k: [{"name": "早班", "due": datetime(2026, 12, 22, 9, 0, tzinfo=SERVER_TZ), "kinds": ["MAA", "MaaEnd"]}]):
        eng_w._maybe_deferred_update()
        why_soon = eng_w._gu_wait_note
    with mock.patch.object(gameupdate, "pending", lambda _s: {"鸣潮": "维护"}), \
         mock.patch.object(gameupdate, "skips", lambda _s: []), \
         mock.patch.object(gameupdate, "run_deferred", lambda *a, **k: (ran_w.append("ran"), ([], [], []))[1]), \
         mock.patch.object(modes, "debug_active", lambda _s, now=None: False), \
         mock.patch.object(engmod.plan, "recent_due_queues", lambda *a, **k: []), \
         mock.patch("ark_relay.features.makeup.waiting", lambda _e, _n: ["MaaEnd"]):
        eng_w._maybe_deferred_update()
        why_mu = eng_w._gu_wait_note
    check("#284 队列后更新等排期开跑与非维护补跑完成后再起",
          (ran_w, "还没开始" in why_soon, "MaaEnd" in why_mu), ([], True, True))

    # 5. echofarm 动态读取周本数量上限（OK-WW 升级到 10 个周本不硬拒绝）
    ok_root = tmpdir()
    src_dir = ok_root / "data" / "apps" / "ok-ww" / "working" / "src" / "task"
    cfg_dir = ok_root / "data" / "apps" / "ok-ww" / "working" / "configs"
    src_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True)
    (src_dir / "FarmEchoTask.py").write_text("total_weekly_number = 10\ntotal_boss_number = 22\n", encoding="utf-8")
    (cfg_dir / "FarmEchoTask.json").write_text("{}", encoding="utf-8")
    cfg_ef = Config()
    cfg_ef.state_dir = tmpdir()
    cfg_ef.okww_dir = ok_root
    # 用已过时刻测，确认通过了 1..10 范围校验（报错是结束时刻或过期，而非「超出范围」）
    ok_b, msg_b = echofarm.start(cfg_ef, 10, "bad-time", "周本10", weekly=True)
    check("echofarm 动态识别 OK-WW 第 10 个周本不按旧常量 9 拒绝",
          (ok_b, "超出范围" in msg_b, "结束时刻" in msg_b), (False, False, True))

    # 6. activity.maybe_run 在调试模式下等待不抢桌面
    sd_a = tmpdir()
    cfg_a = Config()
    cfg_a.state_dir = sd_a
    eng_a = engmod.Engine(cfg_a, source=types.SimpleNamespace(fetch=lambda s: []), state=State(sd_a), notifier=_Notes())
    eng_a._scripts_running = lambda: False
    eng_a._unfinished_queues = lambda n, e: []
    now_a = datetime(2026, 12, 9, 21, 35, tzinfo=SERVER_TZ)
    activity._write(sd_a, "2026-12-09", {"due": (now_a - timedelta(minutes=1)).isoformat(), "result": "booked"})
    modes.set_debug(sd_a, 1, False, now=now_a)
    check("鸣潮活跃晚班补在调试模式开着时不强行开跑", activity.maybe_run(eng_a, now_a), False)


def _part_mac_push_group_wakes_ai():
    """scripts/mac/push.py --group 唤醒 AI / --no-wake 仅留档 / 停手标记文件遵从。"""
    received: list[dict] = []
    wecom_got: list[dict] = []

    class _H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body_raw = self.rfile.read(n).decode("utf-8")
            if self.path == "/wecom-fail":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b'{"errcode":500,"errmsg":"fail"}')
                return
            if self.path == "/wecom-ok":
                wecom_got.append(json.loads(body_raw))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"errcode":0,"errmsg":"ok"}')
                return
            received.append(json.loads(body_raw))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        push_py = ROOT / "scripts" / "mac" / "push.py"
        # 用立即返回 500 的本地桩测 WECOM_BOT_URL：AI 唤醒成功即返 0 且不回退 Server酱
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmpdir()),
            "ARK_ALERT_PUSH_URL": f"http://127.0.0.1:{port}/alert",
        }
        fake_env_dir = Path(env["HOME"]) / ".config" / "ark"
        fake_env_dir.mkdir(parents=True)
        (fake_env_dir / "push.env").write_text(f"WECOM_BOT_URL=http://127.0.0.1:{port}/wecom-fail\n", encoding="utf-8")
        r1 = subprocess.run([sys.executable, str(push_py), "--group", "⚠️ Mac磁盘空间吃紧", "-"],
                            input="剩余 8GiB", text=True, capture_output=True, env=env, timeout=15)
        r2 = subprocess.run([sys.executable, str(push_py), "--group", "每日日报 12-09", "-"],
                            input="今日全绿", text=True, capture_output=True, env=env, timeout=15)
        check("push.py --group 所有群推送无条件先唤醒 AI（告警 fault、日报 info，均 hold=False）",
              (r1.returncode, r2.returncode, len(received),
               [(x["title"], x["class"], x["hold"], x["game"]) for x in received]),
              (0, 0, 2, [
                  ("⚠️ Mac磁盘空间吃紧", "fault", False, "Mac本机"),
                  ("每日日报 12-09", "info", False, "Mac本机"),
              ]))

        # --group --no-wake（及 --no-wake --group）：仅发企微群留档，跳过 :8931 与直连 AI 兜底，失败也不回退 Server酱
        fake_home = Path(env["HOME"])
        dsh_dir = fake_home / "Money" / "手机迁移" / "dsh_web"
        dsh_dir.mkdir(parents=True)
        hit_log = fake_home / "fallback_hits.txt"
        agy_stub = dsh_dir / "agy_send.py"
        agy_stub.write_text(
            f"import pathlib\npathlib.Path({str(hit_log)!r}).open('a').write('agy\\n')\nprint('已投给 f998512b')\n",
            encoding="utf-8",
        )
        claude_stub = dsh_dir / "claude_send.sh"
        claude_stub.write_text(
            f"#!/bin/sh\necho \"claude:$1\" >> {str(hit_log)!r}\nexit 0\n",
            encoding="utf-8",
        )
        claude_stub.chmod(0o755)
        (fake_env_dir / "push.env").write_text(f"WECOM_BOT_URL=http://127.0.0.1:{port}/wecom-ok\n", encoding="utf-8")
        before_alert = len(received)
        r_nw1 = subprocess.run([sys.executable, str(push_py), "--group", "--no-wake", "⚠️ 留档1", "-"],
                               input="已直连唤醒", text=True, capture_output=True, env=env, timeout=15)
        r_nw2 = subprocess.run([sys.executable, str(push_py), "--no-wake", "--group", "⚠️ 留档2", "-"],
                               input="反序参数", text=True, capture_output=True, env=env, timeout=15)
        r_nw_bad = subprocess.run([sys.executable, str(push_py), "--no-wake", "非法单用", "-"],
                                  input="x", text=True, capture_output=True, env=env, timeout=15)
        (fake_env_dir / "push.env").write_text(f"WECOM_BOT_URL=http://127.0.0.1:{port}/wecom-fail\n", encoding="utf-8")
        r_nw_fail = subprocess.run([sys.executable, str(push_py), "--group", "--no-wake", "⚠️ 留档失败", "-"],
                                   input="企微挂了", text=True, capture_output=True, env=env, timeout=15)
        check("push.py --group --no-wake 仅发企微群，不打 :8931、不唤直连 AI、不回退 Server酱，单用被拒",
              (r_nw1.returncode, r_nw2.returncode, len(wecom_got), len(received) - before_alert,
               hit_log.exists(), r_nw_bad.returncode != 0, r_nw_fail.returncode, "Server酱" in r_nw_fail.stderr),
              (0, 0, 2, 0, False, True, 1, False))

        # :8931 不可达时的直连 AI 备援遵守 Gemini停手.txt 与 Claude停手.txt
        import socket as _sock
        with _sock.socket() as _s:
            _s.bind(("127.0.0.1", 0))
            dead_port = _s.getsockname()[1]
        env_down = dict(env, ARK_ALERT_PUSH_URL=f"http://127.0.0.1:{dead_port}/alert")
        cache_dir = fake_home / ".cache" / "ark-relay"
        cache_dir.mkdir(parents=True)
        gem_off = cache_dir / "Gemini停手.txt"
        cla_off = cache_dir / "Claude停手.txt"
        gem_off.write_text("paused\n", encoding="utf-8")
        r_gem_off = subprocess.run([sys.executable, str(push_py), "--group", "⚠️ 测停手1", "-"],
                                   input="skip gemini", text=True, capture_output=True, env=env_down, timeout=15)
        hits_after_gem_off = hit_log.read_text(encoding="utf-8").splitlines() if hit_log.exists() else []
        cla_off.write_text("paused\n", encoding="utf-8")
        r_both_off = subprocess.run([sys.executable, str(push_py), "--group", "⚠️ 测停手2", "-"],
                                    input="skip both", text=True, capture_output=True, env=env_down, timeout=15)
        hits_after_both_off = hit_log.read_text(encoding="utf-8").splitlines() if hit_log.exists() else []
        gem_off.unlink()
        r_cla_off = subprocess.run([sys.executable, str(push_py), "--group", "⚠️ 测停手3", "-"],
                                   input="skip claude only", text=True, capture_output=True, env=env_down, timeout=15)
        hits_after_cla_off = hit_log.read_text(encoding="utf-8").splitlines() if hit_log.exists() else []
        check("push.py 直连备援严格遵从 Gemini停手.txt 与 Claude停手.txt",
              (r_gem_off.returncode, hits_after_gem_off,
               r_both_off.returncode, hits_after_both_off,
               "Gemini已停手" in r_both_off.stderr and "Claude已停手" in r_both_off.stderr,
               r_cla_off.returncode, hits_after_cla_off),
              (0, ["claude:B"], 1, ["claude:B"], True, 0, ["claude:B", "agy"]))

        # ark_watchdog.push 同样同步直送 Mac :8931 唤醒 AI（即使企微群失败也返回 True）
        import importlib.util as _ilu
        win_stubs = {}
        for mod_name in ("pywintypes", "win32api", "win32con", "win32event", "win32service",
                         "win32serviceutil", "win32ts", "servicemanager"):
            if mod_name not in sys.modules:
                m = types.ModuleType(mod_name)
                if mod_name == "pywintypes":
                    m.error = OSError
                if mod_name == "win32serviceutil":
                    m.ServiceFramework = type("ServiceFramework", (), {})
                win_stubs[mod_name] = m
                sys.modules[mod_name] = m
        try:
            wd_spec = _ilu.spec_from_file_location("ark_watchdog_push_test", ROOT / "packaging" / "watchdog" / "ark_watchdog.py")
            wd = _ilu.module_from_spec(wd_spec)
            wd_spec.loader.exec_module(wd)
        finally:
            for mod_name in win_stubs:
                sys.modules.pop(mod_name, None)
        before_wd = len(received)
        with mock.patch.object(wd, "_mac_alert_url", lambda: f"http://127.0.0.1:{port}/alert"), \
             mock.patch.object(wd, "_bot_url", lambda: f"http://127.0.0.1:{port}/wecom-fail"), \
             mock.patch.object(wd, "_log", lambda *a: None):
            wd_ok = wd.push("🚨 中继停了\n连续拉起失败")
        check("ark_watchdog.push 同步直送 Mac :8931 唤醒 AI（企微 500 仍返回 True）",
              (wd_ok, len(received) - before_wd, received[-1]["game"], received[-1]["class"], received[-1]["hold"]),
              (True, 1, "游戏机看门狗", "fault", True))

        # 4-17 kuro_session 导出 + 4-06 月卡回执不冻结剩余天数 + 4-24 终末地/方舟提前列周常与步骤
        from ark_relay.features import resources, snapshot as snapmod
        from ark_relay.features.phone_parts import channel as chmod
        from datetime import date as _date
        cfg_k = types.SimpleNamespace(kurobbs_did="d-123", kurobbs_token="t-456")
        check("resources.kuro_session 导出 did/token 供手机端 401 换新",
              (resources.kuro_session(cfg_k), resources.kuro_session(types.SimpleNamespace(kurobbs_did="", kurobbs_token=""))),
              ({"did": "d-123", "token": "t-456"}, {}))
        mc_line = chmod._line("鸣潮", _date(2026, 12, 20), _date(2026, 12, 9))
        check("月卡回执只写最后领取日，不冻结「还剩 N 天」",
              ("最后一次领取 12 月 20 日" in mc_line, "还剩" in mc_line), (True, False))
        with mock.patch.object(snapmod, "_maaend_planned_steps", lambda now=None: [("启动登录", ""), ("刷体力", "基质"), ("采集", ""), ("领奖励", "")]):
            ef_live = snapmod._parse_live_step("MaaEnd", "[2026-12-09 09:30:01] 任务开始：启动游戏\n")
        check("MaaEnd 实时快照按母本预列当日步骤与总数",
              (ef_live["step_total"], [s["title"] for s in ef_live["steps"]]),
              (4, ["启动登录", "刷体力", "采集", "领奖励"]))
        with mock.patch.object(snapmod, "_maa_planned_weekly_annihilation", lambda: True):
            ak_live = snapmod._parse_live_step("MAA", "2026-12-09 09:00:01 计划执行：开始唤醒\n2026-12-09 09:00:02 计划执行：刷理智\n")
        check("MAA 启用剿灭时在计划步骤里提前列出周本·剿灭",
              any(s["title"] == "周本" and s["detail"] == "剿灭" for s in ak_live["steps"]), True)

        # 1-16 winrun.sh / winps.sh 拦截整盘递归扫描 + 1-11 run-one.sh wait-idle --shutdown 参数校验
        winrun_sh = ROOT / "scripts" / "mac" / "winrun.sh"
        winps_sh = ROOT / "scripts" / "mac" / "winps.sh"
        runone_sh = ROOT / "scripts" / "mac" / "run-one.sh"
        env_dry = dict(os.environ, WINRUN_DRY_RUN="1")
        b1 = subprocess.run(["bash", str(winrun_sh), "--ps", r"Get-ChildItem D:\ -Filter gui.log -Recurse"],
                            capture_output=True, text=True, env=env_dry, timeout=10)
        b2 = subprocess.run(["bash", str(winrun_sh), "dir /s D:\\"],
                            capture_output=True, text=True, env=env_dry, timeout=10)
        b3 = subprocess.run(["bash", str(winps_sh), r"Get-ChildItem D:\ark -Recurse"],
                            capture_output=True, text=True, env=env_dry, timeout=10)
        b4 = subprocess.run(["bash", str(runone_sh), "wait-idle", "--badflag"],
                            capture_output=True, text=True, env=env_dry, timeout=10)
        check("winrun/winps 拦截整盘与顶层递归扫且 run-one 校验 wait-idle 参数",
              (b1.returncode, b2.returncode, b3.returncode, b4.returncode,
               "整盘" in b1.stderr, "整盘" in b3.stderr),
              (3, 3, 3, 2, True, True))

        # 4-18 channel.build_status 同步导出 故障留机 + 全仓 relay 覆盖层出处台账强校验
        from ark_relay.features import modes as _modes
        sd = tmpdir()
        st_off = chmod.state_payload(
            types.SimpleNamespace(automas_dir=None, skland_cred="", kurobbs_did="", kurobbs_token=""),
            sd,
        )
        check("channel.build_status 无留机锁时导出 None（避免 ark-remote 将空对象 {} 误判为开启）",
              (st_off.get("relay") or {}).get("故障留机"), None)
        _modes.set_alarm_hold(sd, "模拟真错留机")
        st_snap = chmod.state_payload(
            types.SimpleNamespace(automas_dir=None, skland_cred="", kurobbs_did="", kurobbs_token=""),
            sd,
        )
        ah_out = (st_snap.get("relay") or {}).get("故障留机") or {}
        check("channel.build_status 同步导出 故障留机 供手机端显示并解除",
              (ah_out.get("on"), "模拟真错留机" in str(ah_out.get("原因") or "")),
              (True, True))
        prov_json = Path.home() / "Money" / "tools" / "feature_provenance.json"
        if prov_json.is_file():
            prov_ov = set((json.loads(prov_json.read_text(encoding="utf-8")).get("relay_overlays") or {}).keys())
            live_ov = {
                f"{sub}/{p.name}"
                for sub in ("okww_files/parts", "automas_files")
                for p in sorted((ROOT / "relay" / "ark_relay" / "features" / sub).glob("*.py.txt"))
            }
            check("所有中继覆盖层均已在 feature_provenance.json 登记出处（防误判为多余补丁）",
                  sorted(live_ov - prov_ov), [])
    finally:
        srv.shutdown()
        srv.server_close()


def _part_kicked_offline_and_retry_fight_fix():
    """2026-12-10 三游被挤号顶下线非故障识别（不锁机）+ 同班重试理智作战不误报 #248。"""
    from ark_relay.core import notify, texts
    from ark_relay.core.config import RunRecord, SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.features import collector_maa, collector_maaend, handle, outcome

    t0 = datetime(2026, 12, 10, 9, 0, 54, tzinfo=SERVER_TZ)
    t1 = datetime(2026, 12, 10, 9, 14, 53, tzinfo=SERVER_TZ)
    maa_root = tmpdir()
    iface = maa_root / "debug" / "interface"
    iface.mkdir(parents=True, exist_ok=True)
    shot = iface / "2026.12.10-09.13.54.846_raw.png"
    shot.write_bytes(b"\x89PNG\r\n")

    # 1. MAA 被挤号识别：未进游戏硬拒；仅候选列表不误判；实命中标题页/掉线弹窗则识别
    real_ocr = "^RK\\〖冒日S\n开始唤醒\n玩家\n扫码登录\n账号管理\n查看公告\n设置"
    check("未完成开始唤醒时绝不误判为被挤号",
          collector_maa.detect_maa_kicked_offline(
              maa_root, t0, t1, raw={"in_game": False}, ocr_fn=lambda _p: real_ocr),
          "")
    check("仅候选列表包含 OfflineConfirm 不误判",
          collector_maa.detect_maa_kicked_offline(
              maa_root, t0, t1,
              app_log='{"to_be_recognized":["EndOfClueExchange@OfflineConfirm"]}',
              raw={"in_game": True}, ocr_fn=lambda _p: "基建会客室"),
          "")
    check("asst.log 实命中 OfflineConfirm 节点即识别被挤号",
          bool(collector_maa.detect_maa_kicked_offline(
              maa_root, t0, t1,
              app_log='SubTaskStart {"task":"OfflineConfirm"}',
              raw={"in_game": True}, ocr_fn=lambda _p: "")),
          True)
    check("已进游戏后失败截图退回开始唤醒登录页即识别被挤号",
          "开始唤醒" in collector_maa.detect_maa_kicked_offline(
              maa_root, t0, t1, raw={"in_game": True}, ocr_fn=lambda _p: real_ocr),
          True)

    # 2. 三游统一 _kicked_offline_reason 判定
    r_maa = RunRecord("2026-12-10/arknights/MAA-05-00-49", "MAA", "arknights", t0, t1, False,
                      ["基建换班"], raw={"maa_kicked_offline": "退回登录页"})
    r_okww = RunRecord("2026-12-10/wuwa/OK-WW-05-20-00", "OK-WW", "wuwa", t0, t1, False,
                       [f"每日任务：{outcome.KICKED_SAY}"],
                       raw={"okww_error": f"每日任务：{outcome.KICKED_SAY}"})
    r_ef_pure = RunRecord("2026-12-10/endfield/MaaEnd-05-30-00", "MaaEnd", "endfield", t0, t1, False,
                          ["自动采集", "领取奖励"],
                          raw={"maaend_logged_out_at": "09:35:00",
                               "maaend_fail_causes": {"自动采集": collector_maaend.LOGGED_OUT,
                                                      "领取奖励": collector_maaend.LOGGED_OUT}})
    r_ef_mix = RunRecord("2026-12-10/endfield/MaaEnd-05-30-01", "MaaEnd", "endfield", t0, t1, False,
                         ["自动采集", "基质"],
                         raw={"maaend_logged_out_at": "09:35:00",
                              "maaend_fail_causes": {"自动采集": collector_maaend.LOGGED_OUT,
                                                     "基质": collector_maaend.BAG_FULL}})
    check("三游纯被挤号识别（混合真错不豁免）",
          (bool(handle._kicked_offline_reason(r_maa)),
           bool(handle._kicked_offline_reason(r_okww)),
           bool(handle._kicked_offline_reason(r_ef_pure)),
           bool(handle._kicked_offline_reason(r_ef_mix))),
          (True, True, True, False))

    # 3. 顶下线通知豁免故障留机锁 + 重试成功后静默不推群
    ktitle = texts.kicked_offline_title("明日方舟")
    check("被挤号未跑完通知归类 notice 且不锁机",
          (notify.alarm_class(ktitle), notify.is_hold_exempt(ktitle)),
          ("notice", True))
    pushed: list[tuple] = []
    sd = tmpdir()
    eng = types.SimpleNamespace(
        cfg=types.SimpleNamespace(state_dir=sd, automas_dir=None, maa_dir=maa_root, history_dir=None),
        state=State(sd),
        notifier=types.SimpleNamespace(send=lambda t, b, **k: pushed.append((t, b, k)) or []),
        _pending={("MAA", "arknights"): r_maa},
        _persist_pending=lambda: None,
        log_tails={},
    )
    r_ok = RunRecord("2026-12-10/arknights/MAA-05-14-54", "MAA", "arknights",
                     datetime(2026, 12, 10, 9, 15, 14, tzinfo=SERVER_TZ),
                     datetime(2026, 12, 10, 9, 26, 20, tzinfo=SERVER_TZ), True, [])
    handle._retry_healed(eng, r_ok, ("MAA", "arknights"))
    check("被挤号后重试成功不推故障群报警", pushed, [])

    # 4. #248 回归：Attempt 1 已刷理智、Attempt 2 关理智任务重跑其余项 → 零误报；无前次刷关仍报
    r1 = RunRecord("2026-12-10/arknights/MAA-05-00-49", "MAA", "arknights", t0, t1, False,
                   ["基建换班"], raw={"fight_count": 19, "sanity_spent": 114, "stages": ["1-7"]})
    eng.state.append_ledger(r1)
    log2_off = '[2026-12-10 09:15:30][INF] Index 1, Type "Fight", Name 理智任务, IsEnable false\n'
    log2_on = '[2026-12-10 09:15:30][INF] Index 1, Type "Fight", Name 理智任务, IsEnable true\n'
    check("同班重试关理智且前次已刷关 → 认出前次记录跳过误报",
          handle._maa_fight_done_in_shift(eng, r_ok, log2_off), r1.run_id)
    check("理智任务仍开着时绝不跳过复核",
          handle._maa_fight_done_in_shift(eng, r_ok, log2_on), "")
    sd_empty = tmpdir()
    eng_empty = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=sd_empty, automas_dir=None),
                                      state=State(sd_empty))
    check("同班没有任何前次刷关记录时绝不跳过复核",
          handle._maa_fight_done_in_shift(eng_empty, r_ok, log2_off), "")
    check("undone_label 将 fight 译为中文理智作战",
          handle.undone_label(outcome.verdict([outcome.Check("理智作战实际刷了关", False, "未刷", key=outcome.FIGHT_KEY)], "MAA")),
          "理智作战")


if __name__ == "__main__":
    run_parts([
        _part_per_game_phone_queue,
        _part_modes_missed_selfupdate_and_pending,
        _part_mac_push_group_wakes_ai,
        _part_kicked_offline_and_retry_fight_fix,
    ])
