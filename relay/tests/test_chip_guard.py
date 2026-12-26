"""End-to-end & adversarial tests for Arknights #1 priority Skland chip inventory guard
(>= 10 normal chips & >= 8 equivalent dual chips across all 8 classes, overriding any stage/event
on open PR days with on-demand sanity potions and exact target-drop stopping).
"""
from __future__ import annotations

# ruff: noqa: PLC0415
import copy
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import sys
import textwrap
import types
from unittest import mock

from _parts import check, run_parts, tmpdir

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Real Skland depot snapshot of uid=19237299 captured 2026-12-24 00:20 JST
REAL_20261224_DEPOT = {
    "3211": 32, "3212": 9, "3213": 4,   # 先锋 (PR-C): 32 >= 10, 4 + 9/2 = 8.5 >= 8 (OK)
    "3221": 1,  "3222": 1, "3223": 1,   # 近卫 (PR-D): chip 1 (need 9), dual 1+0.5=1.5 (need 13 packs)
    "3231": 20, "3232": 8, "3233": 4,   # 重装 (PR-A): 20 >= 10, 4 + 8/2 = 8.0 >= 8 (OK)
    "3241": 11, "3242": 9, "3243": 4,   # 狙击 (PR-B): 11 >= 10, 4 + 9/2 = 8.5 >= 8 (OK)
    "3251": 8,  "3252": 8, "3253": 0,   # 术师 (PR-B): chip 8 (need 2), dual 0+8/2=4.0 (need 8 packs)
    "3261": 16, "3262": 16, "3263": 1,  # 医疗 (PR-A): 16 >= 10, 1 + 16/2 = 9.0 >= 8 (OK)
    "3271": 35, "3272": 10, "3273": 0,  # 辅助 (PR-C): 35 >= 10, dual 0+10/2=5.0 (need 6 packs)
    "3281": 8,  "3282": 0, "3283": 3,   # 特种 (PR-D): chip 8 (need 2), dual 3+0/2=3.0 (need 10 packs)
}


class _FakeNotifier:
    def __init__(self):
        self.sent: list[tuple[str, str, bool]] = []

    def send(self, title: str, body: str, **kw) -> list[str]:
        self.sent.append((title, body, bool(kw.get("alert", False))))
        return []


def _deep_merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = v


def _setup_sandbox(tmp: Path, *, stage: str = "1-7", med: int = 0, if_act: bool = False):
    from ark_relay.core.config import Config
    from ark_relay.features import commands, stagegate

    automas = tmp / "AUTO-MAS"
    maa_dir = tmp / "maa"
    state_dir = tmp / "state"
    (automas / "config").mkdir(parents=True, exist_ok=True)
    (maa_dir / "resource" / "tasks" / "Stages").mkdir(parents=True, exist_ok=True)
    (maa_dir / "cache" / "gui").mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    tasks_doc = {
        "1-7": {}, "Episode1": {}, "FT-6": {},
        "PR-A-1": {}, "PR-A-2": {}, "PR-B-1": {}, "PR-B-2": {},
        "PR-C-1": {}, "PR-C-2": {}, "PR-D-1": {}, "PR-D-2": {},
    }
    (maa_dir / "resource" / "tasks" / "tasks.json").write_text(json.dumps(tasks_doc), encoding="utf-8")
    stagegate._cache.update(sig=None, keys=None)

    (automas / "config" / "queues.yaml").write_text("order: []\ndata: {}\n", encoding="utf-8")
    (automas / "config" / "scripts.yaml").write_text(textwrap.dedent(f"""\
        order:
          - uid: sid-maa
            type: MaaConfig
        data:
          sid-maa:
            Info:
              Name: MAA
              Path: {json.dumps(str(maa_dir))}
            users:
              order:
                - uid: uid-1
                  type: MaaUserConfig
              data:
                uid-1:
                  Info:
                    Name: arknights
                    Status: true
                    RemainedDay: -1
                  Stage:
                    StageMode: Fixed
                    Stage: {stage}
                    Stage_1: '-'
                    Stage_2: '-'
                    Stage_3: '-'
                    MedicineNumb: {med}
                    SeriesNumb: '0'
                  Task:
                    IfFight: true
                    IfActivityFirst: {'true' if if_act else 'false'}
        """), encoding="utf-8")

    user_state = {
        "Info": {"Name": "arknights", "Status": True, "RemainedDay": -1},
        "Stage": {
            "StageMode": "Fixed", "Stage": stage, "Stage_1": "-", "Stage_2": "-", "Stage_3": "-",
            "MedicineNumb": med, "SeriesNumb": "0",
        },
        "Task": {"IfFight": True, "IfActivityFirst": if_act},
    }

    def fake_mas(path: str, body=None, timeout=10):
        if path == "/api/scripts/get":
            return {"data": {"sid-maa": {"Info": {"Name": "MAA", "Path": str(maa_dir)}}}}
        if path == "/api/scripts/user/get":
            return {"data": {"uid-1": user_state}}
        if path == "/api/scripts/user/update":
            _deep_merge(user_state, (body or {}).get("data") or {})
            return {"status": "success", "code": 200}
        raise AssertionError(f"unexpected _mas path: {path}")

    commands._mas = fake_mas
    stagegate._live_maa_users = lambda mas_get=None: [user_state]
    cfg = Config(history_dir=tmp / "hist", automas_dir=automas, state_dir=state_dir, maa_dir=maa_dir)
    return cfg, user_state


def _part_deficit_math_and_real_1224_schedule():
    """Exact deficit math (2 packs == 1 dual chip, >=8 equiv dual, >=10 normal chip)
    and Thu/Fri/Sat open-day schedule on real 2026-12-24 Skland inventory.
    """
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import chip_guard

    defs = {st.spec.role: (st.need_chip, st.need_pack, st.equiv_dual_text)
            for st in chip_guard.deficits_of(REAL_20261224_DEPOT)}
    check("真实仓库恰好检出 4 个未达标职业，先锋/重装(4+8/2=8)/狙击/医疗零误报",
          defs,
          {
              "近卫": (9, 13, "1.5"),
              "术师": (2, 8, "4"),
              "辅助": (0, 6, "5"),
              "特种": (2, 10, "3"),
          })

    # Game day boundary: 2026-12-24 03:50 CST is still Wednesday game day (PR-C & PR-D open!),
    # while 2026-12-24 08:45 CST is Thursday game day (PR-A & PR-C open -> only PR-C-2!).
    wed_late = datetime(2026, 12, 24, 3, 50, tzinfo=SERVER_TZ)
    thu_am = datetime(2026, 12, 24, 8, 45, tzinfo=SERVER_TZ)
    fri_am = datetime(2026, 12, 25, 8, 45, tzinfo=SERVER_TZ)
    sat_am = datetime(2026, 12, 26, 8, 45, tzinfo=SERVER_TZ)

    check("03:50 北京时间仍属周三游戏日（开放 PR-D 与 PR-C）",
          [t["stage"] for t in chip_guard.plan_for_moment(REAL_20261224_DEPOT, wed_late)],
          ["PR-D-1", "PR-D-2", "PR-C-2"])
    p_thu = chip_guard.plan_for_moment(REAL_20261224_DEPOT, thu_am)
    check("周四（12-24 早班）仅开放 PR-A/PR-C，精准命中 PR-C-2 刷 6 个辅助芯片组",
          [(t["stage"], t["drop_id"], t["drop_count"], t["series"], t["auto_mas_medicine"] > 0) for t in p_thu],
          [("PR-C-2", "3272", 6, 1, True)])
    p_fri = chip_guard.plan_for_moment(REAL_20261224_DEPOT, fri_am)
    check("周五（12-25 早班）开放 PR-B，依次排入 PR-B-1(术师芯片×2) 与 PR-B-2(术师芯片组×8)",
          [(t["stage"], t["drop_id"], t["drop_count"]) for t in p_fri],
          [("PR-B-1", "3251", 2), ("PR-B-2", "3252", 8)])
    p_sat = chip_guard.plan_for_moment(REAL_20261224_DEPOT, sat_am)
    check("周六（12-26）PR-D 缺口最大排最前，涵盖 PR-D-1/PR-D-2",
          [t["stage"] for t in p_sat][:2],
          ["PR-D-1", "PR-D-2"])


def _part_multiday_replay_and_skland_lag_reconcile():
    """Full Thu -> Fri -> Sat multi-shift lifecycle with Skland 30-min lag reconciliation,
    RNG split recovery on shared PR-D-2, plain-Chinese copy verification, and clean restore to 1-7.
    """
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import chip_guard

    tmp = tmpdir("chip-multiday-")
    cfg, user_state = _setup_sandbox(tmp, stage="1-7", med=0, if_act=False)
    notifier = _FakeNotifier()
    sk_depot = dict(REAL_20261224_DEPOT)
    sk_get = lambda: {"items": [{"id": k, "count": str(v)} for k, v in sk_depot.items()]}  # noqa: E731
    fake_eng = types.SimpleNamespace(cfg=cfg)

    # 1. Thu 12-24 08:45: overrides 1-7 -> PR-C-2, writes chip_fight_plan.json
    t_thu_boot = datetime(2026, 12, 24, 8, 45, tzinfo=SERVER_TZ)
    ch1, det1 = chip_guard.enforce(cfg, notifier, now=t_thu_boot, sk_get=sk_get)
    plan_file = cfg.state_dir / chip_guard.CHIP_PLAN_FILENAME
    plan_doc = json.loads(plan_file.read_text(encoding="utf-8"))
    check("周四开机接管为 PR-C-2 + 连战 1 + 按需理智药，并写出作战计划文件",
          (ch1, "PR-C-2" in det1, user_state["Stage"]["Stage"], user_state["Stage"]["SeriesNumb"],
           user_state["Stage"]["MedicineNumb"] >= 4, plan_doc["tasks"][0]["drop_id"],
           plan_doc["tasks"][0]["drop_count"], plan_doc["base"]["stage_plan"]),
          (True, True, "PR-C-2", "1", True, "3272", 6, ["1-7"]))

    # Second tick before run: idempotent, zero duplicate notification
    ch_dup, _ = chip_guard.enforce(cfg, notifier, now=datetime(2026, 12, 24, 8, 50, tzinfo=SERVER_TZ), sk_get=sk_get)
    check("同一缺口重复巡检零重复改写零重复推送", (ch_dup, len(notifier.sent)), (False, 1))

    # 2. Thu 09:20: MAA finishes dropping 6 辅助芯片组, while Skland API STILL lags at 3272=10!
    # First seed last_depot in state as real fetch_depot does
    st_data = chip_guard._load_state(cfg.state_dir)
    st_data["last_depot"] = dict(sk_depot)
    chip_guard._save_state(cfg.state_dir, st_data)
    rec_thu = types.SimpleNamespace(
        script="MAA", run_id="2026-12-24/arknights/MAA-09-00-01",
        drops={"辅助芯片组": 6, "先锋芯片组": 5}, raw={},
    )
    with mock.patch("time.time", return_value=datetime(2026, 12, 24, 9, 20, tzinfo=SERVER_TZ).timestamp()):
        chip_guard.on_record(fake_eng, rec_thu)
    ch_rest, det_rest = chip_guard.enforce(
        cfg, notifier, now=datetime(2026, 12, 24, 9, 21, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    check("森空岛延迟未刷新时凭本机刚刷掉落立即判定 PR-C 达标，删计划文件并恢复 1-7 + 理智药 0",
          (ch_rest, det_rest, user_state["Stage"]["Stage"], user_state["Stage"]["MedicineNumb"],
           user_state["Stage"]["SeriesNumb"], plan_file.exists()),
          (True, "1-7（理智药 0 个）", "1-7", 0, "0", False))

    # If user immediately spends 8 辅助芯片组 in-game (Skland drops to 8 < pre_depot 10), new deficit is caught!
    sk_depot["3272"] = 8
    eff_spent = chip_guard.fetch_depot(
        cfg, state_dir=cfg.state_dir, sk_get=sk_get,
        now_ts=datetime(2026, 12, 24, 9, 40, tzinfo=SERVER_TZ).timestamp(),
    )
    check("玩家消耗芯片导致森空岛库存低于开刷前基线时，立即按新低库存暴露缺口",
          eff_spent["3272"], 8)
    # Put Skland caught-up Thursday state (3272 = 16) for Friday test
    sk_depot["3272"] = 16

    # 3. Fri 12-25 08:45: PR-B opens -> PR-B-1 (3251x2) + PR-B-2 (3252x8)
    ch_fri, _ = chip_guard.enforce(
        cfg, notifier, now=datetime(2026, 12, 25, 8, 45, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    fri_doc = json.loads(plan_file.read_text(encoding="utf-8"))
    check("周五自动接管 PR-B-1 与 PR-B-2 两关连刷",
          (ch_fri, user_state["Stage"]["Stage"], [(t["stage"], t["drop_count"]) for t in fri_doc["tasks"]]),
          (True, "PR-B-1", [("PR-B-1", 2), ("PR-B-2", 8)]))
    sk_depot["3251"] = 10
    sk_depot["3252"] = 16
    ch_fri_done, _ = chip_guard.enforce(
        cfg, notifier, now=datetime(2026, 12, 25, 9, 30, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    check("周五刷完术师芯片与芯片组后恢复 1-7", (ch_fri_done, user_state["Stage"]["Stage"]), (True, "1-7"))

    # 4. Sat 12-26 08:45: PR-D opens -> morning run gets 3221->10, 3281->10, 3222->14, but 3282 only 8 (2 short!)
    ch_sat1, _ = chip_guard.enforce(
        cfg, notifier, now=datetime(2026, 12, 26, 8, 45, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    check("周六早班接管 PR-D-1", (ch_sat1, user_state["Stage"]["Stage"]), (True, "PR-D-1"))
    sk_depot.update({"3221": 10, "3281": 10, "3222": 14, "3282": 8})
    ch_sat2, _ = chip_guard.enforce(
        cfg, notifier, now=datetime(2026, 12, 26, 21, 20, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    sat2_doc = json.loads(plan_file.read_text(encoding="utf-8"))
    check("周六晚班自动收尾同关另一职业剩余 2 个特种芯片组（PR-D-2 3282×2）",
          (ch_sat2, user_state["Stage"]["Stage"],
           [(t["stage"], t["drop_id"], t["drop_count"]) for t in sat2_doc["tasks"]]),
          (True, "PR-D-2", [("PR-D-2", "3282", 2)]))
    sk_depot["3282"] = 10
    ch_all_done, _ = chip_guard.enforce(
        cfg, notifier, now=datetime(2026, 12, 26, 21, 50, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    check("八大职业全部达标后彻底恢复 1-7 + 理智药 0",
          (ch_all_done, user_state["Stage"]["Stage"], user_state["Stage"]["MedicineNumb"], plan_file.exists()),
          (True, "1-7", 0, False))

    # Every notification sent must pass texts.plain() with 0 jargon/English leaks and alert=False
    bad_plain = [(t, texts.plain(t) + texts.plain(b), al) for t, b, al in notifier.sent
                 if texts.plain(t) or texts.plain(b) or al]
    check("全部芯片接管与恢复通知 100% 通过 texts.plain() 且均为非报警通知", bad_plain, [])


def _part_overrides_active_event_and_resource_collection():
    """#1 priority overrides active SideStory event + IfActivityFirst=True, restores active event
    when done, falls back to 1-7 if event expired meanwhile, and respects resourceCollection all-open.
    """
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import chip_guard

    tmp = tmpdir("chip-event-ov-")
    cfg, user_state = _setup_sandbox(tmp, stage="FT-6", med=999, if_act=True)
    sa_path = cfg.maa_dir / "cache" / "gui" / "StageActivityV2.json"
    sa_path.write_text(json.dumps({
        "Official": {
            "sideStoryStage": {
                "actFT": {
                    "Activity": {
                        "Tip": "SideStory「测试活动」",
                        "StageName": "测试活动",
                        "UtcStartTime": "2026/12/20 16:00:00",
                        "UtcExpireTime": "2026/12/25 03:59:59",
                        "TimeZone": 8,
                    },
                    "Stages": [{"Display": "FT-6", "Value": "FT-6"}],
                }
            },
            "resourceCollection": {
                "Tip": "资源收集",
                "UtcStartTime": "2026/12/24 04:00:00",
                "UtcExpireTime": "2026/12/25 03:59:59",
                "TimeZone": 8,
                "IsResourceCollection": True,
            },
        }
    }, ensure_ascii=False), encoding="utf-8")

    # Only PR-D (normally closed on Thursday!) is deficient, but resourceCollection is open on 12-24!
    depot = {k: 20 for k in REAL_20261224_DEPOT}
    depot.update({"3221": 7, "3222": 16, "3223": 0})  # 近卫普通芯片 7/10 (need 3 on PR-D-1)
    sk_get = lambda: {"items": [{"id": k, "count": str(v)} for k, v in depot.items()]}  # noqa: E731

    ch_on, _ = chip_guard.enforce(
        cfg, None, now=datetime(2026, 12, 24, 9, 0, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    check("全天开放期间周四也能接管 PR-D-1，且无视活动关 FT-6 与活动关优先开关",
          (ch_on, user_state["Stage"]["Stage"], user_state["Task"]["IfActivityFirst"]),
          (True, "PR-D-1", False))

    # Finished while FT-6 is still active (12-24 10:00 < 12-25 03:59) -> restores FT-6 + med=999 + IfActivityFirst=True!
    depot["3221"] = 10
    ch_back_ev, _ = chip_guard.enforce(
        cfg, None, now=datetime(2026, 12, 24, 10, 0, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    check("活动未结束时芯片刷满原样恢复活动关 FT-6 + 理智药 999 + 活动关优先开启",
          (ch_back_ev, user_state["Stage"]["Stage"], user_state["Stage"]["MedicineNumb"],
           user_state["Task"]["IfActivityFirst"]),
          (True, "FT-6", 999, True))

    # Now trigger override again, and finish AFTER FT-6 expired (12-25 09:00 > 12-25 03:59) -> falls back to 1-7 + med=0!
    depot["3251"] = 6  # PR-B open on Friday 12-25
    chip_guard.enforce(cfg, None, now=datetime(2026, 12, 25, 8, 45, tzinfo=SERVER_TZ), sk_get=sk_get)
    depot["3251"] = 10
    ch_exp, _ = chip_guard.enforce(
        cfg, None, now=datetime(2026, 12, 25, 9, 30, tzinfo=SERVER_TZ), sk_get=sk_get,
    )
    check("芯片刷完时若原活动关 FT-6 已过期，安全退回 1-7 + 理智药 0",
          (ch_exp, user_state["Stage"]["Stage"], user_state["Stage"]["MedicineNumb"]),
          (True, "1-7", 0))


def _part_gui_hook_and_boot_reload():
    """zz_automas_training_first.py injects target-drop chip FightTasks before base FightTask,
    never touches Annihilation, strips temporary tasks from ConfigFile/gui.new.json,
    and boot_stages._automas_jobfix restarts idle AUTO-MAS on Windows when hook payload updates.
    """
    import boot_stages
    from ark_relay.core import config, engine as engine_mod
    from ark_relay.features import automas_keeper as jf

    tf_src = jf.payload("zz_automas_training_first.py").decode()
    ns: dict = {}
    exec(compile(tf_src.split("\ntry:\n    for _m in IO_MODULES:")[0], "zz_automas_training_first.py", "exec"), ns)

    tmp = tmpdir("chip-hook-")
    plan_p = tmp / "chip_fight_plan.json"
    plan_p.write_text(json.dumps({
        "game_day": "2026-12-25",
        "expires_at": datetime.now().timestamp() + 3600,
        "tasks": [
            {"stage": "PR-B-1", "drop_id": "3251", "drop_name": "术师芯片", "drop_count": 2, "medicine": 5, "series": 1},
            {"stage": "PR-B-2", "drop_id": "3252", "drop_name": "术师芯片组", "drop_count": 8, "medicine": 16, "series": 1},
        ],
        "base": {"stage_plan": ["1-7"], "use_optional": False, "use_medicine": False, "medicine": 0, "series": 0},
    }, ensure_ascii=False), encoding="utf-8")

    fight_base = {
        "$type": "FightTask", "TaskType": "Fight", "Name": "理智作战", "IsEnable": True,
        "StagePlan": ["PR-B-1"], "UseMedicine": True, "MedicineCount": 1, "Series": 1,
        "EnableTargetDrop": False, "DropId": "", "DropCount": 0,
    }
    anni_task = {
        "$type": "FightTask", "TaskType": "Fight", "Name": "当期剿灭", "IsEnable": True,
        "StagePlan": ["Annihilation"], "UseMedicine": False, "MedicineCount": 0,
    }

    old_env = os.environ.get("ARK_CHIP_PLAN_FILE")
    os.environ["ARK_CHIP_PLAN_FILE"] = str(plan_p)
    try:
        # 1. Annihilation-only queue must NEVER be altered
        q_anni = {"Configurations": {"Default": {"TaskQueue": [copy.deepcopy(anni_task)]}}}
        check("剿灭趟完全不插芯片任务", ns["apply_chip_fight_plan"](q_anni), False)
        check("剿灭 StagePlan 保持原样", q_anni["Configurations"]["Default"]["TaskQueue"][0]["StagePlan"], ["Annihilation"])

        # 2. Normal fight queue gets PR-B-1 + PR-B-2 target-drop tasks + trailing 1-7 base task
        q_norm = {"Configurations": {"Default": {"TaskQueue": [copy.deepcopy(fight_base)]}}}
        ok_inj = ns["apply_chip_fight_plan"](q_norm)
        tq = q_norm["Configurations"]["Default"]["TaskQueue"]
        check("常规理智作战成功展开为 PR-B-1(指定2个) -> PR-B-2(指定8个) -> 1-7(0药收尾)",
              (ok_inj,
               [(t["Name"], t["StagePlan"], t["EnableTargetDrop"], t["DropId"], t["DropCount"],
                 t["UseMedicine"], t["MedicineCount"], t["Series"]) for t in tq]),
              (True, [
                  ("芯片优先-PR-B-1", ["PR-B-1"], True, "3251", 2, True, 5, 1),
                  ("芯片优先-PR-B-2", ["PR-B-2"], True, "3252", 8, True, 16, 1),
                  ("理智作战", ["1-7"], False, "", 0, False, 0, 0),
              ]))

        # 3. Stripping before saving back to ConfigFile/gui.new.json removes all 芯片优先-* tasks
        stripped = ns["_strip_training_first"](q_norm)
        check("写回母本前干净剥离全部芯片优先临时任务",
              (stripped, [t["Name"] for t in q_norm["Configurations"]["Default"]["TaskQueue"]]),
              (True, ["理智作战"]))
    finally:
        if old_env is None:
            os.environ.pop("ARK_CHIP_PLAN_FILE", None)
        else:
            os.environ["ARK_CHIP_PLAN_FILE"] = old_env

    # 4. Windows boot reload when heal() updates base Python Lib hooks while AUTO-MAS is idle
    root = tmp / "automas"
    py_home = root / "runtime" / "environment" / "python" / "cpython-3.12.13-windows-x86_64-none"
    (py_home / "Lib").mkdir(parents=True, exist_ok=True)
    root.joinpath(*jf.SITE_PACKAGES).mkdir(parents=True, exist_ok=True)
    root.joinpath(*jf.PYVENV_CFG).write_text(f"home = {py_home}\n", encoding="utf-8")
    revived = []
    lg = logging.getLogger("ark.test_chip_guard")
    lg.propagate = False
    with mock.patch.object(config, "IS_WINDOWS", True), \
         mock.patch.object(boot_stages, "shell_running", return_value=True), \
         mock.patch.object(engine_mod.Engine, "_scripts_running", staticmethod(lambda: False)), \
         mock.patch.object(boot_stages, "_revive_automas", side_effect=lambda: revived.append("revive")), \
         mock.patch.object(boot_stages, "_wait_for_api", return_value=2.0):
        boot_stages._stage_automas_jobfix(types.SimpleNamespace(automas_dir=root), lg)
        boot_stages._stage_automas_jobfix(types.SimpleNamespace(automas_dir=root), lg)  # 2nd call: put == [] -> no revive
    check("开机补丁更新且无任务在跑时仅重启一次 AUTO-MAS 加载新补丁", revived, ["revive"])


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_deficit_math_and_real_1224_schedule,
        _part_multiday_replay_and_skland_lag_reconcile,
        _part_overrides_active_event_and_resource_collection,
        _part_gui_hook_and_boot_reload,
    ]))
