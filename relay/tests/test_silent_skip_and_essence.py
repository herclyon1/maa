"""Regression tests for MaaEnd AutoEssence sanity (#215), filler follow-up (<80 vs >=80), and fail-loud silent-skip removal."""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import logging
import os as _os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, run_parts, tmpdir

_RELAY_ROOT = Path(__file__).resolve().parents[1]
if str(_RELAY_ROOT) not in sys.path:
    sys.path.insert(0, str(_RELAY_ROOT))


class _Grab(logging.Handler):
    """Capture warning/error records cleanly for isolated part assertions."""

    def __init__(self, level=logging.WARNING):
        super().__init__(level)
        self.recs: list[tuple[int, str, object]] = []

    def emit(self, record):
        self.recs.append((record.levelno, record.getMessage(), getattr(record, "ark_alarm", None)))


def _wrap_logger(logger: logging.Logger, level=logging.WARNING):
    h = _Grab(level)
    old_level = logger.level
    logger.addHandler(h)
    return h, lambda: (logger.removeHandler(h), logger.setLevel(old_level))


def _write_maaend_defs(root: Path) -> Path:
    md = root / "maaend"
    tasks_dir = md / "tasks"
    (tasks_dir / "AutoEssence" / "Location").mkdir(parents=True, exist_ok=True)
    (tasks_dir / "AutoEssence" / "Target").mkdir(parents=True, exist_ok=True)
    (md / "interface.json").write_text(json.dumps({
        "import": [
            "tasks/AutoEssence/AutoEssence.json",
            "tasks/AutoEssence/Location/ChooseLocation.json",
            "tasks/AutoEssence/Target/Target.json",
        ],
    }, ensure_ascii=False), encoding="utf-8")
    (tasks_dir / "AutoEssence" / "AutoEssence.json").write_text(json.dumps({
        "task": [{"name": "AutoEssence", "label": "基质刷取"}],
        "option": {
            "AutoEssenceMenu": {
                "type": "select",
                "cases": [
                    {"name": "Target", "option": ["AutoEssenceWeaponTypeSword"]},
                    {"name": "Random", "option": ["AutoEssenceChooseLocation"]},
                ],
            },
            "AutoEssenceDoOverride": {"type": "switch", "default_case": "No"},
        },
    }, ensure_ascii=False), encoding="utf-8")
    (tasks_dir / "AutoEssence" / "Location" / "ChooseLocation.json").write_text(json.dumps({
        "option": {
            "AutoEssenceChooseLocation": {
                "type": "checkbox",
                "cases": [{"name": "Valley"}, {"name": "Mine"}, {"name": "Dam"}],
            },
        },
    }, ensure_ascii=False), encoding="utf-8")
    (tasks_dir / "AutoEssence" / "Target" / "Target.json").write_text(json.dumps({
        "option": {
            "AutoEssenceWeaponTypeSword": {
                "type": "switch",
                "default_case": "No",
                "cases": [
                    {"name": "Yes", "option": ["AutoEssenceTargetWeaponSword"]},
                    {"name": "No"},
                ],
            },
            "AutoEssenceTargetWeaponSword": {"type": "checkbox", "cases": [{"name": "wpn_sword_0001"}]},
        },
    }, ensure_ascii=False), encoding="utf-8")
    return md


def _write_maaend_master(root: Path, *, mode_name: str = "Target", enabled_daily: bool = True) -> tuple[Path, Path]:
    am = root / "automas"
    cfg_dir = am / "data" / "script_maaend_1" / "Default" / "ConfigFile"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    master = cfg_dir / "mxu-MaaEnd.json"
    doc = {
        "instances": [{
            "id": "automas",
            "name": "AUTO-MAS",
            "controllerName": "电脑端-后台",
            "tasks": [
                {
                    "taskId": "__entry__",
                    "taskName": "__Entry",
                    "enabled": True,
                    "enabledByController": {"电脑端-后台": True},
                },
                {
                    "taskId": "ess",
                    "taskName": "AutoEssence",
                    "enabled": True,
                    "enabledByController": {"电脑端-后台": True},
                    "optionValues": {
                        "AutoEssenceMenu": {"type": "select", "caseName": mode_name},
                        "AutoEssenceDoOverride": {"type": "switch", "value": True},
                        "AutoEssenceChooseLocation": {"type": "checkbox", "caseNames": ["Valley"]},
                        "AutoEssenceWeaponTypeSword": {"type": "switch", "value": True},
                        "AutoEssenceTargetWeaponSword": {"type": "checkbox", "caseNames": ["wpn_sword_0001"]},
                    },
                },
                {
                    "taskId": "daily",
                    "taskName": "AutoDaily",
                    "enabled": enabled_daily,
                    "enabledByController": {"电脑端-后台": enabled_daily},
                    "optionValues": {"X": 1},
                },
            ],
        }],
    }
    master.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return am, master


def _make_eng(root: Path, am: Path, md: Path, now: datetime):
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State

    sd = root / "state"
    sd.mkdir(parents=True, exist_ok=True)
    hroot = root / "history"
    hroot.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        history_dir=hroot,
        automas_dir=am,
        maaend_dir=md,
        state_dir=sd,
        okww_dir=root / "okww",
    )
    st = State(sd)

    class _Notifier:
        def __init__(self):
            self.sent = []

        def send(self, title, body, *, alert=False):
            self.sent.append((title, body, alert))
            return []

    eng = SimpleNamespace(
        cfg=cfg,
        state=st,
        notifier=_Notifier(),
        _scripts_running=lambda: False,
        _script_running=lambda _s: False,
        _unfinished_queues=lambda _now, _entries: [],
        _recent_entries=lambda _now: [],
        _deferred_update_busy=lambda: False,
        _push_state=None,
    )
    return eng, cfg, st


def _part_maaend_essence_sanity_cases():
    from ark_relay.core import collector, config, texts
    from ark_relay.features import collector_maaend, report

    d = tmpdir("ark-ess-sanity-")
    config.reset_read_json_errs()

    def _parse(name: str, text: str) -> dict:
        p = d / name
        p.write_text(text, encoding="utf-8")
        return collector_maaend.parse_maaend_log(p)

    # 1. 2026-11-29 shape: 1 run, double claim, target met early -> spent=160, sanity=75
    log_1129 = "\n".join([
        "[2026-11-29 09:50:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-29 09:50:01.000] 📌目标地点：谷地",
        "[2026-11-29 09:51:24.272] 当前理智 235/360",
        "[2026-11-29 09:52:23.908] 👆点击单倍领取按钮",
        "[2026-11-29 09:52:24.451] 👆点击双倍领取按钮",
        "[2026-11-29 09:52:25.020] 👆点击确认领取按钮",
        "[2026-11-29 09:53:13.938] ✅已完成一次基质刷取",
        "[2026-11-29 09:53:14.275] 🎯目标模式：勾选武器的基质均已满足，结束任务",
        "[2026-11-29 09:53:43.075] 任务完成: 🎱基质刷取",
        "[2026-11-29 09:53:43.494] 任务开始: 🏅日常奖励领取",
        "[2026-11-29 09:54:15.731] 获得以下物品：",
        "[2026-11-29 09:54:15.731] 应急理智加强剂 ×1",
        "[2026-11-29 09:54:15.731] 任务完成: 🏅日常奖励领取",
    ])
    g29 = _parse("1129.log", log_1129)
    check("11-29 spent", g29.get("maaend_sanity_spent"), 160)
    check("11-29 sanity", g29.get("sanity"), 75)
    check("11-29 not runs_only", g29.get("maaend_sanity_runs_only"), None)
    check("11-29 essence_met", g29.get("maaend_essence_met"), True)

    # 2. 2026-11-28 shape: 280->120->0 + tail potion 补充理智 -> spent=320, sanity=40
    log_1128 = "\n".join([
        "[2026-11-28 10:22:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-28 10:23:17.119] 当前理智 280/360",
        "[2026-11-28 10:24:17.797] 👆点击单倍领取按钮",
        "[2026-11-28 10:24:18.314] 👆点击双倍领取按钮",
        "[2026-11-28 10:24:18.874] 👆点击确认领取按钮",
        "[2026-11-28 10:25:06.809] ✅已完成一次基质刷取",
        "[2026-11-28 10:25:10.542] 当前理智 120/360",
        "[2026-11-28 10:26:07.167] 👆点击单倍领取按钮",
        "[2026-11-28 10:26:07.691] 👆点击双倍领取按钮",
        "[2026-11-28 10:26:08.233] 👆点击确认领取按钮",
        "[2026-11-28 10:26:12.625] ✖️关闭体力不足弹窗",
        "[2026-11-28 10:26:16.000] 补充理智",
        "[2026-11-28 10:26:22.182] 👆点击确认领取按钮",
        "[2026-11-28 10:27:19.563] ✅已完成一次基质刷取",
        "[2026-11-28 10:27:22.635] 当前理智 0/360",
        "[2026-11-28 10:27:30.903] 补充理智",
        "[2026-11-28 10:27:43.268] 😴**体力不足，任务结束**",
        "[2026-11-28 10:27:43.342] 任务完成: 🎱基质刷取",
        "[2026-11-28 10:28:02.444] 获得以下物品：",
        "[2026-11-28 10:28:02.444] 应急理智加强剂 ×1",
    ])
    g28 = _parse("1128.log", log_1128)
    check("11-28 spent", g28.get("maaend_sanity_spent"), 320)
    check("11-28 sanity (0+40 potion)", g28.get("sanity"), 40)

    # 3. 2026-11-27 shape: Run1 double(160) + Run2 low-sp fallback single(80) -> spent=240, sanity=75
    log_1127 = "\n".join([
        "[2026-11-27 09:42:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-27 09:43:11.592] 当前理智 194/360",
        "[2026-11-27 09:44:18.625] 👆点击单倍领取按钮",
        "[2026-11-27 09:44:19.157] 👆点击双倍领取按钮",
        "[2026-11-27 09:44:19.702] 👆点击确认领取按钮",
        "[2026-11-27 09:45:06.322] ✅已完成一次基质刷取",
        "[2026-11-27 09:45:09.443] 当前理智 34/360",
        "[2026-11-27 09:46:24.952] 👆点击单倍领取按钮",
        "[2026-11-27 09:46:25.482] 👆点击双倍领取按钮",
        "[2026-11-27 09:46:26.028] 👆点击确认领取按钮",
        "[2026-11-27 09:46:29.428] ✖️关闭体力不足弹窗",
        "[2026-11-27 09:46:40.063] 👆点击确认领取按钮",
        "[2026-11-27 09:46:43.446] ✖️关闭体力不足弹窗",
        "[2026-11-27 09:47:13.410] ✅已完成一次基质刷取",
        "[2026-11-27 09:47:16.510] 当前理智 75/360",
        "[2026-11-27 09:47:23.680] 😴**体力不足，任务结束**",
        "[2026-11-27 09:47:24.000] 任务完成: 🎱基质刷取",
        "[2026-11-27 09:47:56.097] 获得以下物品：",
        "[2026-11-27 09:47:56.097] 应急理智加强剂 ×1",
    ])
    g27 = _parse("1127.log", log_1127)
    check("11-27 spent", g27.get("maaend_sanity_spent"), 240)
    check("11-27 sanity", g27.get("sanity"), 75)

    # 4. 2026-11-26 shape -> spent=240, sanity=55
    log_1126 = "\n".join([
        "[2026-11-26 16:52:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-26 16:53:32.945] 当前理智 134/360",
        "[2026-11-26 16:54:42.469] 👆点击单倍领取按钮",
        "[2026-11-26 16:54:43.004] 👆点击双倍领取按钮",
        "[2026-11-26 16:54:43.567] 👆点击确认领取按钮",
        "[2026-11-26 16:54:46.952] ✖️关闭体力不足弹窗",
        "[2026-11-26 16:54:51.168] 补充理智",
        "[2026-11-26 16:54:57.002] 👆点击确认领取按钮",
        "[2026-11-26 16:55:46.789] ✅已完成一次基质刷取",
        "[2026-11-26 16:55:50.731] 当前理智 14/360",
        "[2026-11-26 16:57:05.140] 👆点击单倍领取按钮",
        "[2026-11-26 16:57:05.653] 👆点击双倍领取按钮",
        "[2026-11-26 16:57:06.210] 👆点击确认领取按钮",
        "[2026-11-26 16:57:09.588] ✖️关闭体力不足弹窗",
        "[2026-11-26 16:57:20.672] 👆点击确认领取按钮",
        "[2026-11-26 16:57:24.059] ✖️关闭体力不足弹窗",
        "[2026-11-26 16:57:54.603] ✅已完成一次基质刷取",
        "[2026-11-26 16:57:57.755] 当前理智 55/360",
        "[2026-11-26 16:58:04.939] 😴**体力不足，任务结束**",
        "[2026-11-26 16:58:05.100] 任务完成: 🎱基质刷取",
        "[2026-11-26 17:35:23.547] 获得以下物品：",
        "[2026-11-26 17:35:23.547] 应急理智加强剂 ×1",
    ])
    g26 = _parse("1126.log", log_1126)
    check("11-26 spent", g26.get("maaend_sanity_spent"), 240)
    check("11-26 sanity", g26.get("sanity"), 55)

    # 5. Pure AutoEssence follow-up (no item blocks!): 0/360 + tail potion -> 40; 169 double claim -> 9
    pure_potion = "\n".join([
        "[2026-11-29 10:10:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-29 10:11:00.000] 当前理智 160/360",
        "[2026-11-29 10:11:30.000] 👆点击单倍领取按钮",
        "[2026-11-29 10:11:31.000] 👆点击双倍领取按钮",
        "[2026-11-29 10:11:32.000] 👆点击确认领取按钮",
        "[2026-11-29 10:12:00.000] ✅已完成一次基质刷取",
        "[2026-11-29 10:12:05.000] 当前理智 0/360",
        "[2026-11-29 10:12:12.000] 补充理智",
        "[2026-11-29 10:12:20.000] 😴**体力不足，任务结束**",
        "[2026-11-29 10:12:21.000] 任务完成: 🎱基质刷取",
    ])
    gp = _parse("pure_potion.log", pure_potion)
    check("pure filler spent", gp.get("maaend_sanity_spent"), 160)
    check("pure filler tail potion sanity (blocks=False)", gp.get("sanity"), 40)

    pure_tail = "\n".join([
        "[2026-11-29 10:15:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-29 10:16:00.000] 当前理智 169/360",
        "[2026-11-29 10:16:30.000] 👆点击单倍领取按钮",
        "[2026-11-29 10:16:31.000] 👆点击双倍领取按钮",
        "[2026-11-29 10:16:32.000] 👆点击确认领取按钮",
        "[2026-11-29 10:17:00.000] ✅已完成一次基质刷取",
        "[2026-11-29 10:17:01.000] 😴**体力不足，任务结束**",
        "[2026-11-29 10:17:02.000] 任务完成: 🎱基质刷取",
    ])
    gt = _parse("pure_tail.log", pure_tail)
    check("pure filler 169->9 spent", gt.get("maaend_sanity_spent"), 160)
    check("pure filler 169->9 sanity", gt.get("sanity"), 9)

    # 6. Future explicit single fallback focus line + single-only claim + early met after 2 runs + legacy 09-04
    explicit_fb = "\n".join([
        "[2026-11-29 11:00:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-29 11:00:10.000] 当前理智 100/360",
        "[2026-11-29 11:00:20.000] 👆点击单倍领取按钮",
        "[2026-11-29 11:00:21.000] 👆点击双倍领取按钮",
        "[2026-11-29 11:00:22.000] 👆点击确认领取按钮",
        "[2026-11-29 11:00:25.000] ✖️关闭体力不足弹窗",
        "[2026-11-29 11:00:28.000] 👆点击单倍领取按钮",
        "[2026-11-29 11:00:29.000] 👆点击确认领取按钮",
        "[2026-11-29 11:00:50.000] ✅已完成一次基质刷取",
        "[2026-11-29 11:00:51.000] 任务完成: 🎱基质刷取",
    ])
    gfb = _parse("explicit_fb.log", explicit_fb)
    check("explicit fallback single cost", (gfb.get("maaend_sanity_spent"), gfb.get("sanity")), (80, 20))

    single_only = "\n".join([
        "[2026-11-29 11:05:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-29 11:05:10.000] 当前理智 200/360",
        "[2026-11-29 11:05:20.000] 👆点击单倍领取按钮",
        "[2026-11-29 11:05:22.000] 👆点击确认领取按钮",
        "[2026-11-29 11:05:45.000] ✅已完成一次基质刷取",
        "[2026-11-29 11:05:46.000] 🎯目标模式：勾选武器的基质均已满足，结束任务",
        "[2026-11-29 11:05:47.000] 任务完成: 🎱基质刷取",
    ])
    gso = _parse("single_only.log", single_only)
    check("single claim 200->120", (gso.get("maaend_sanity_spent"), gso.get("sanity")), (80, 120))

    multi_early = "\n".join([
        "[2026-11-29 11:10:00.000] 任务开始: 🎱基质刷取",
        "[2026-11-29 11:10:10.000] 当前理智 360/360",
        "[2026-11-29 11:10:20.000] 👆点击单倍领取按钮",
        "[2026-11-29 11:10:21.000] 👆点击双倍领取按钮",
        "[2026-11-29 11:10:22.000] 👆点击确认领取按钮",
        "[2026-11-29 11:10:40.000] ✅已完成一次基质刷取",
        "[2026-11-29 11:10:45.000] 当前理智 200/360",
        "[2026-11-29 11:10:55.000] 👆点击单倍领取按钮",
        "[2026-11-29 11:10:56.000] 👆点击双倍领取按钮",
        "[2026-11-29 11:10:57.000] 👆点击确认领取按钮",
        "[2026-11-29 11:11:10.000] ✅已完成一次基质刷取",
        "[2026-11-29 11:11:11.000] 🎯目标模式：勾选武器的基质均已满足，结束任务",
        "[2026-11-29 11:11:12.000] 任务完成: 🎱基质刷取",
    ])
    gme = _parse("multi_early.log", multi_early)
    check("multi early target met", (gme.get("maaend_sanity_spent"), gme.get("sanity")), (320, 40))

    legacy_0904 = "\n".join([
        "[2026-09-04 09:10:00.000] 任务开始: 🎱基质刷取",
        "[2026-09-04 09:10:50.000] ✅已完成一次基质刷取",
        "[2026-09-04 09:10:55.000] 当前理智 37/360",
        "[2026-09-04 09:10:56.000] 😴**理智不足，结束任务**",
        "[2026-09-04 09:10:57.000] 任务完成: 🎱基质刷取",
    ])
    glg = _parse("legacy_0904.log", legacy_0904)
    check("legacy 09-04 1-reading runs_only & sanity",
          (glg.get("maaend_sanity_spent"), glg.get("maaend_sanity_runs_only"), glg.get("sanity")),
          (None, 1, 37))

    # 7. refresh_raw clears old runs_only/sanity=235 -> 75 and _alert_daily_missing_readings stays clean
    hroot = d / "history"
    rundir = hroot / "2026-11-29" / "uuid-1129"
    rundir.mkdir(parents=True)
    (rundir / "0.log").write_text(log_1129, encoding="utf-8")
    stale_entry = {
        "run_id": "2026-11-29/endfield/MaaEnd-05-29-59",
        "script": "MaaEnd",
        "user": "endfield",
        "ok": True,
        "sanity": 235,
        "sanity_full_at": "旧",
        "finished": "2026-11-29T09:54:20+08:00",
        "raw": {
            "automas_record_id": "uuid-1129",
            "maaend_farm": "基质刷取",
            "maaend_farm_runs": 1,
            "maaend_sanity_spent": None,
            "maaend_sanity_runs_only": 1,
        },
    }
    fresh = collector.refresh_raw(stale_entry, hroot, None)
    check("refresh_raw updated sanity=75 & spent=160 & popped runs_only",
          (fresh["sanity"], fresh["raw"].get("maaend_sanity_spent"), fresh["raw"].get("maaend_sanity_runs_only")),
          (75, 160, None))
    check("refresh_raw updated sanity_full_at != 旧", fresh.get("sanity_full_at") not in ("", "旧", None), True)

    grab_rep, release_rep = _wrap_logger(report.log)
    try:
        report._alert_daily_missing_readings([fresh])
        check("refresh_raw entry triggers zero missing-reading alerts", grab_rep.recs, [])
        report._alert_daily_missing_readings([{
            "run_id": "2026-11-29/endfield/MaaEnd-09-00-00",
            "script": "MaaEnd",
            "ok": True,
            "sanity": None,
            "raw": {"maaend_farm": "基质刷取", "maaend_farm_runs": 1, "maaend_sanity_spent": 160},
        }])
        check("missing sanity entry emits WARNING",
              len(grab_rep.recs) == 1 and "剩余理智读数缺失" in grab_rep.recs[0][1]
              and texts.plain(grab_rep.recs[0][1]) == [],
              True)
    finally:
        release_rep()


def _part_essence_followup_lifecycle():
    from ark_relay.core import engine
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import essence, hardlock, makeup, modes, report, shutdown

    # A. <80 sanity left -> switches Target->Random but books NO follow-up
    d1 = tmpdir("ark-ess-low-")
    md1 = _write_maaend_defs(d1)
    am1, master1 = _write_maaend_master(d1)
    eng1, cfg1, _ = _make_eng(d1, am1, md1, datetime(2026, 11, 29, 10, 0, tzinfo=SERVER_TZ))
    t0 = datetime(2026, 11, 29, 9, 53, tzinfo=SERVER_TZ)
    rec1 = RunRecord(
        run_id="2026-11-29/endfield/MaaEnd-09-50-00",
        script="MaaEnd", user="endfield", started=t0 - timedelta(minutes=3), finished=t0,
        ok=True, raw={"maaend_essence_met": True, "sanity": 75},
    )
    essence.on_record(eng1, rec1, "2026-11-29")
    essence.step(eng1, t0 + timedelta(minutes=1))
    check("<80 switches to Random", essence.mode(json.loads(master1.read_text(encoding="utf-8"))), essence.RANDOM)
    check("<80 books no followup", essence._followup_file(cfg1.state_dir, "2026-11-29").exists(), False)
    check("<80 holding is empty", essence.holding(eng1, t0 + timedelta(minutes=2)), "")

    # B. >=80 sanity left (169) -> switches, holds during block/debug, narrows & dispatches, holds ShutdownFSM Gate 10, lands & restores
    d2 = tmpdir("ark-ess-169-")
    md2 = _write_maaend_defs(d2)
    am2, master2 = _write_maaend_master(d2)
    t_base = datetime(2026, 11, 29, 10, 0, tzinfo=SERVER_TZ)
    eng2, cfg2, st2 = _make_eng(d2, am2, md2, t_base)
    rec2 = RunRecord(
        run_id="2026-11-29/endfield/MaaEnd-09-55-00",
        script="MaaEnd", user="endfield", started=t_base - timedelta(minutes=5), finished=t_base,
        ok=True, raw={"maaend_essence_met": True, "sanity": 169},
    )
    dispatched_calls: list[str] = []
    cache_clears: list[int] = []
    orig_dispatch = makeup._dispatch
    orig_forget = engine.forget_scripts_cache
    orig_snap = engine._automas_snapshot
    snap_state = {"running": False}
    makeup._dispatch = lambda script: (dispatched_calls.append(script) or (True, "ok"))
    engine.forget_scripts_cache = lambda: cache_clears.append(1)
    engine._automas_snapshot = (
        lambda: {"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "Running"}}}}}}]}
        if snap_state["running"]
        else {"tasks": []}
    )
    try:
        modes.set_debug(cfg2.state_dir, cycles=1, now=t_base)
        essence.on_record(eng2, rec2, "2026-11-29")
        essence.step(eng2, t_base + timedelta(minutes=1))
        fup = essence._read_followup(cfg2.state_dir, "2026-11-29")
        check("169 switched master to Random", essence.mode(json.loads(master2.read_text(encoding="utf-8"))), essence.RANDOM)
        check("169 booked followup", (fup.get("result"), fup.get("sanity_left")), ("booked", 169))
        check("debug blocks immediate dispatch", dispatched_calls, [])
        check("essence.holding active when booked", bool(essence.holding(eng2, t_base + timedelta(minutes=1))), True)

        modes.set_debug(cfg2.state_dir, off=True, now=t_base + timedelta(minutes=2))
        essence.step(eng2, t_base + timedelta(minutes=2))
        check("idle after debug off dispatches MaaEnd once", dispatched_calls, ["MaaEnd"])
        check("cache cleared on dispatch", len(cache_clears), 1)
        fup_disp = essence._read_followup(cfg2.state_dir, "2026-11-29")
        check("followup marked dispatched", fup_disp.get("result"), "dispatched")
        doc_narrowed = json.loads(master2.read_text(encoding="utf-8"))
        tasks_map = {t["taskName"]: bool(t["enabled"]) for t in doc_narrowed["instances"][0]["tasks"]}
        check("narrowed master keeps __Entry & AutoEssence True, disables AutoDaily",
              tasks_map, {"__Entry": True, "AutoEssence": True, "AutoDaily": False})
        check("narrowed master keeps Random mode", essence.mode(doc_narrowed), essence.RANDOM)
        check("narrow.json and master-backup.json exist",
              essence._narrow_file(cfg2.state_dir).exists() and essence._backup_file(cfg2.state_dir).exists(), True)

        # Report wait & ShutdownFSM Gate 10 hold with code == "essence-filler"：只暂缓关机，不写 shutdown_forfeit
        eng2.cfg.automas_dir = am2
        rep_wait = report._report_wait(eng2, t_base + timedelta(minutes=3), [])
        check("report holds while followup dispatched", bool(rep_wait), True)
        fsm = shutdown.ShutdownFSM(eng2, t_base + timedelta(minutes=3))
        held = fsm.n10_activity_holding()
        if held:
            fsm.a_n10_activity_holding()
        check("ShutdownFSM Gate 10 catches essence followup", held, True)
        check("Gate 10 verdict code is essence-filler, no shutdown_forfeit written",
              (fsm.verdict.code, fsm.eng.state.store.get("marks", "shutdown_forfeit")),
              ("essence-filler", None))

        # Landing record even with manual_stop closes followup and restores master!
        snap_state["running"] = True
        check("filler_still_running True while dispatched & MaaEnd running",
              essence.filler_still_running(cfg2.state_dir, t_base + timedelta(minutes=5)), True)
        snap_state["running"] = False

        rec_fup = RunRecord(
            run_id="2026-11-29/endfield/MaaEnd-10-08-00",
            script="MaaEnd", user="endfield",
            started=t_base + timedelta(minutes=2, seconds=5),
            finished=t_base + timedelta(minutes=8),
            ok=False, raw={"manual_stop": "停一切", "sanity": 9},
        )
        essence.on_record(eng2, rec_fup, "2026-11-29")
        fup_land = essence._read_followup(cfg2.state_dir, "2026-11-29")
        check("followup landed despite manual_stop", (fup_land.get("result"), fup_land.get("record")),
              ("landed", rec_fup.run_id))
        doc_restored = json.loads(master2.read_text(encoding="utf-8"))
        restored_map = {t["taskName"]: bool(t["enabled"]) for t in doc_restored["instances"][0]["tasks"]}
        check("master AutoDaily restored to True", restored_map, {"__Entry": True, "AutoEssence": True, "AutoDaily": True})
        check("narrow files removed after landing",
              not essence._narrow_file(cfg2.state_dir).exists() and not essence._backup_file(cfg2.state_dir).exists(), True)
        check("essence.holding clears after landing", essence.holding(eng2, t_base + timedelta(minutes=9)), "")

        # Dispatch failure -> immediate restore, backoff retry, gave_up alarm at MAX_TRIES
        d3 = tmpdir("ark-ess-fail-")
        md3 = _write_maaend_defs(d3)
        am3, master3 = _write_maaend_master(d3, mode_name="Random")
        eng3, cfg3, _ = _make_eng(d3, am3, md3, t_base)
        essence._write_followup(cfg3.state_dir, "2026-11-29", {
            "v": 1, "day": "2026-11-29", "run_id": "2026-11-29/endfield/MaaEnd-09-55-00",
            "sanity_left": 169, "booked_at": t_base.isoformat(), "result": "booked", "tries": 0,
        })
        makeup._dispatch = lambda _s: (False, "队列正忙")
        grab_ess, release_ess = _wrap_logger(essence.log)
        try:
            for k in range(essence.FOLLOWUP_MAX_TRIES):
                tk = t_base + timedelta(seconds=k * (essence.FOLLOWUP_RETRY_GAP_S + 10))
                essence.step(eng3, tk)
                fup_fail = essence._read_followup(cfg3.state_dir, "2026-11-29")
                doc_after_fail = json.loads(master3.read_text(encoding="utf-8"))
                daily_on = any(t["taskName"] == "AutoDaily" and t["enabled"] for t in doc_after_fail["instances"][0]["tasks"])
                check(f"dispatch fail try {k+1} restores AutoDaily immediately", daily_on, True)
            check("after MAX_TRIES result is gave_up", fup_fail.get("result"), "gave_up")
            check("one group alarm emitted on final gave_up",
                  any(alarm and alarm[0] == essence.texts.ESSENCE_FOLLOWUP_FAILED for _, _, alarm in grab_ess.recs),
                  True)
        finally:
            release_ess()

        # Boot fallback try_restore via master-backup.json + restore_broken guard
        d4 = tmpdir("ark-ess-bak-")
        md4 = _write_maaend_defs(d4)
        am4, master4 = _write_maaend_master(d4, mode_name="Random")
        eng4, cfg4, _ = _make_eng(d4, am4, md4, t_base)
        orig_txt = master4.read_text(encoding="utf-8")
        ok_n, _ = essence.narrow_for_filler(cfg4, "r-bak", t_base)
        check("narrow_for_filler ok", ok_n, True)
        essence._narrow_file(cfg4.state_dir).write_text("{broken json", encoding="utf-8")
        back, err = essence.try_restore(cfg4, eng4.notifier)
        check("corrupt narrow falls back to master-backup.json", (bool(back), err, master4.read_text(encoding="utf-8") == orig_txt), (True, "", True))
        # Also before_power_cut block sanity check: 08:30 blocks followup
        check("08:30 before_power_cut active", hardlock.before_power_cut(datetime(2026, 11, 29, 8, 30, tzinfo=SERVER_TZ)), True)

        # C. next_moment + stale (>45m) + cross-day settling
        d5 = tmpdir("ark-ess-settle-")
        md5 = _write_maaend_defs(d5)
        am5, master5 = _write_maaend_master(d5, mode_name="Random")
        eng5, cfg5, _ = _make_eng(d5, am5, md5, t_base)
        essence._write_followup(cfg5.state_dir, "2026-11-29", {
            "v": 1, "day": "2026-11-29", "run_id": "2026-11-29/endfield/MaaEnd-09-55-00",
            "sanity_left": 169, "booked_at": (t_base - timedelta(minutes=5)).isoformat(),
            "dispatched_at": t_base.isoformat(), "result": "couldnt_run", "tries": 1,
        })
        m_retry = essence.next_moment(cfg5.state_dir, t_base + timedelta(seconds=10))
        check("next_moment returns Retry wakeup for couldnt_run",
              m_retry is not None and m_retry[0] == t_base + timedelta(seconds=essence.FOLLOWUP_RETRY_GAP_S),
              True)

        # Stale >45m dispatched followup restores master, marks gave_up, alarms once
        ok_n5, _ = essence.narrow_for_filler(cfg5, "r-stale", t_base)
        check("narrow for stale test", ok_n5, True)
        essence._write_followup(cfg5.state_dir, "2026-11-29", {
            "v": 1, "day": "2026-11-29", "run_id": "r-stale",
            "sanity_left": 169, "booked_at": t_base.isoformat(),
            "dispatched_at": t_base.isoformat(), "result": "dispatched", "tries": 1,
        })
        m_stale = essence.next_moment(cfg5.state_dir, t_base + timedelta(minutes=10))
        check("next_moment returns Stale wakeup for dispatched",
              m_stale is not None and m_stale[0] == t_base + essence.FOLLOWUP_STALE + timedelta(seconds=1),
              True)
        grab_s5, rel_s5 = _wrap_logger(essence.log)
        try:
            essence.step(eng5, t_base + essence.FOLLOWUP_STALE + timedelta(seconds=5))
            f5 = essence._read_followup(cfg5.state_dir, "2026-11-29")
            check("stale followup gave_up and restored",
                  (f5.get("result"), bool(f5.get("alarmed")), essence._narrow_file(cfg5.state_dir).exists()),
                  ("gave_up", True, False))
            check("stale followup alarmed once",
                  sum(1 for _, _, al in grab_s5.recs if al and al[0] == essence.texts.ESSENCE_FOLLOWUP_FAILED),
                  1)
            # Cross-day yesterday booked settles to gave_up & alarms once, not twice
            yday = (t_base - timedelta(days=1)).strftime("%Y-%m-%d")
            essence._write_followup(cfg5.state_dir, yday, {
                "v": 1, "day": yday, "run_id": "r-yday",
                "sanity_left": 120, "booked_at": (t_base - timedelta(days=1)).isoformat(),
                "result": "booked", "tries": 0,
            })
            essence.step(eng5, t_base + essence.FOLLOWUP_STALE + timedelta(seconds=10))
            essence.step(eng5, t_base + essence.FOLLOWUP_STALE + timedelta(seconds=20))
            fy = essence._read_followup(cfg5.state_dir, yday)
            check("cross-day followup gave_up and alarmed once total",
                  (fy.get("result"), bool(fy.get("alarmed")),
                   sum(1 for _, _, al in grab_s5.recs if al and al[0] == essence.texts.ESSENCE_FOLLOWUP_FAILED)),
                  ("gave_up", True, 2))
        finally:
            rel_s5()
    finally:
        makeup._dispatch = orig_dispatch
        engine.forget_scripts_cache = orig_forget
        engine._automas_snapshot = orig_snap


def _part_silent_skip_fail_loud():
    from ark_relay.core import collector, config, ledger, plan, texts
    from ark_relay.features import (
        activity,
        annihilation,
        banners,
        collector_maa,
        collector_maaend,
        needtable,
        okww_overlay,
        outcome,
        report,
        sanity_plan,
        weeklyboss,
    )

    config.reset_read_json_errs()
    warnings_seen: list[str] = []

    def _cap(mod):
        return _wrap_logger(mod.log)

    # 1. okww_overlay.drift & last_report / report_line
    empty_dir = tmpdir("ark-okww-empty-")
    check("okww_overlay.drift(empty dir) stays []", okww_overlay.drift(empty_dir), [])
    bad_okww = tmpdir("ark-okww-nosrc-")
    (bad_okww / "data" / "apps" / "ok-ww").mkdir(parents=True)
    (bad_okww / "data" / "apps" / "ok-ww" / "app.json").write_text("{}", encoding="utf-8")
    nosrc = okww_overlay.drift(bad_okww)
    check("okww_overlay.drift missing src flags explicit error", [x["got"] for x in nosrc], ["src-missing"])
    check("okww_overlay missing src CN name exists", okww_overlay._TARGET_CN.get("src", "") != "", True)

    empty_src = tmpdir("ark-okww-0cls-")
    es_task = empty_src.joinpath(*okww_overlay._SRC, "task")
    es_task.mkdir(parents=True)
    (es_task / "empty.py").write_text("# comment only\n", encoding="utf-8")
    nocls = okww_overlay.drift(empty_src)
    check("okww_overlay.drift 0-class src flags src-empty", [x["got"] for x in nocls], ["src-empty"])

    orig_report_path = okww_overlay.REPORT
    try:
        okww_overlay.REPORT = empty_dir / "overlay-report.json"
        okww_overlay.REPORT.write_text("{corrupt", encoding="utf-8")
        g, rel = _cap(okww_overlay)
        try:
            lr = okww_overlay.last_report()
            rl = okww_overlay.report_line()
            check("corrupt REPORT marked _report_corrupt", lr.get("_report_corrupt"), True)
            check("report_line surfaces corrupt REPORT", bool(rl), True)
            check("last_report logged WARNING once", len(g.recs), 1)
            warnings_seen.append(g.recs[0][1])
        finally:
            rel()
    finally:
        okww_overlay.REPORT = orig_report_path

    # 2. ledger test_windows & torn JSONL
    sd = tmpdir("ark-ledger-corrupt-")
    (sd / "test-windows.json").write_text("{bad", encoding="utf-8")
    g, rel = _cap(ledger)
    try:
        check("corrupt test-windows returns [] with WARNING", (ledger.test_windows(sd), len(g.recs)), ([], 1))
        warnings_seen.append(g.recs[0][1])
        st = ledger.State(sd)
        st.ledger_path("2026-11-29").write_text("{bad-json-line\n", encoding="utf-8")
        check("_ledger_run_ids warns on torn JSONL", (st._ledger_run_ids("2026-11-29"), len(g.recs) >= 2), (set(), True))
    finally:
        rel()

    # 3. collector _record_identity & refresh_raw & collector_maa / collector_maaend / outcome unreadable log (IsADirectoryError)
    dir_as_file = sd / "not_a_file"
    dir_as_file.mkdir()
    for label, mod, fn in (
        ("collector_maa", collector_maa, lambda: collector_maa.parse_maa_log(dir_as_file)),
        ("collector_maaend", collector_maaend, lambda: collector_maaend.parse_maaend_log(dir_as_file)),
        ("outcome", outcome, lambda: outcome.parse_okww_log(dir_as_file)),
    ):
        g, rel = _cap(mod)
        try:
            res = fn()
            check(f"{label} unreadable log returns {{}} with WARNING once", (res, len(g.recs)), ({}, 1))
            warnings_seen.append(g.recs[0][1])
            check(f"{label} deduplicated on second call", (fn(), len(g.recs)), ({}, 1))
        finally:
            rel()

    bad_rec = sd / "2026-11-29" / "endfield" / "MaaEnd-09-00-00.json"
    bad_rec.parent.mkdir(parents=True)
    bad_rec.write_text("{corrupt", encoding="utf-8")
    g, rel = _cap(collector)
    try:
        check("_record_identity corrupt warns once", (collector._record_identity(bad_rec, sd), len(g.recs)), (None, 1))
        warnings_seen.append(g.recs[0][1])
    finally:
        rel()

    # 4. 坏记录文件：照样告警，但不再卡死关机和日报（独立盲审 b5868ab3 VETO 的回归）
    from ark_relay.features import essence as _essence
    USER_DUMP = ("请排查", "请检查", "请核查", "请手动", "请处理")
    act_f = activity._file(sd, "2026-11-29")
    act_f.parent.mkdir(parents=True, exist_ok=True)
    act_f.write_text("{bad", encoding="utf-8")
    g, rel = _cap(activity)
    try:
        fake_eng = SimpleNamespace(cfg=SimpleNamespace(state_dir=sd))
        t_act = datetime(2026, 11, 29, 12, 0, tzinfo=config.SERVER_TZ)
        hold_msg = activity.holding(fake_eng, t_act)
        quarantined = sorted(x.name for x in act_f.parent.glob("2026-11-29.json.corrupt-*"))
        check("activity.holding on corrupt file: no block, WARNINGs emitted, file quarantined",
              (hold_msg, len(g.recs), len(quarantined), act_f.exists()), ("", 2, 1, False))
        check("activity.holding 6h later still not blocking",
              activity.holding(fake_eng, t_act + timedelta(hours=6)), "")
        check("activity corrupt WARNING has no user-dump wording", any(w in g.recs[0][1] for w in USER_DUMP), False)
        warnings_seen.append(g.recs[0][1])
    finally:
        rel()

    ess_sd = tmpdir("ark-essence-corrupt-")
    ess_eng = SimpleNamespace(cfg=SimpleNamespace(state_dir=ess_sd))
    t_ess = datetime(2026, 11, 29, 12, 0, tzinfo=config.SERVER_TZ)
    (ess_sd / "essence").mkdir(parents=True, exist_ok=True)
    (ess_sd / "essence" / "followup-2026-11-28.json").write_text("{bad", encoding="utf-8")
    (ess_sd / "essence" / "followup-2026-11-29.json").write_text("{bad", encoding="utf-8")
    g, rel = _cap(_essence)
    try:
        ess_hold = _essence.holding(ess_eng, t_ess)
        ess_q = sorted(x.name for x in (ess_sd / "essence").glob("followup-*.json.corrupt-*"))
        check("essence.holding on 2 corrupt followup files: no block, 2 WARNING, both quarantined",
              (ess_hold, len(g.recs), len(ess_q)), ("", 2, 2))
        check("essence.holding 6h later still not blocking", _essence.holding(ess_eng, t_ess + timedelta(hours=6)), "")
        check("essence corrupt WARNING has no user-dump wording",
              any(w in m for _, m, _ in g.recs for w in USER_DUMP), False)
        warnings_seen.extend(m for _, m, _ in g.recs)
    finally:
        rel()

    # 隔离不了（那个位置是个文件夹）：照样告警、照样放行，不能卡死
    dir_sd = tmpdir("ark-essence-dir-")
    dir_eng = SimpleNamespace(cfg=SimpleNamespace(state_dir=dir_sd))
    (dir_sd / "essence" / "followup-2026-11-29.json").mkdir(parents=True)
    g, rel = _cap(_essence)
    try:
        check("essence.holding with unquarantinable (directory) record: warns, not blocking",
              (_essence.holding(dir_eng, t_ess), len(g.recs) >= 1), ("", True))
    finally:
        rel()

    # 通用读盘告警的原文也不许叫人动手
    cfg_bad = tmpdir("ark-readjson-") / "x.json"
    cfg_bad.write_text("{bad", encoding="utf-8")
    config.reset_read_json_errs()
    g, rel = _wrap_logger(config._CONFIG_LOG)
    try:
        config.read_json_loud(cfg_bad, what="测试文件", logger=config._CONFIG_LOG, expect_type=dict)
    finally:
        rel()
    check("read_json_loud warning has no user-dump wording", any(w in m for _, m, _ in g.recs for w in USER_DUMP), False)

    retry_f = sd / "collect-retry" / "2026-11-29.json"
    retry_f.parent.mkdir(parents=True, exist_ok=True)
    retry_f.write_text("{bad", encoding="utf-8")
    g, rel = _cap(report)
    try:
        check("report._has_day_external_anomalies fail-closed + WARNING",
              (report._has_day_external_anomalies(sd, "2026-11-29"), report._retry_tech_line(sd, "2026-11-29"), len(g.recs)),
              (True, "", 1))
        warnings_seen.append(g.recs[0][1])
    finally:
        rel()

    # 5. banners, plan asar, weeklyboss, sanity_plan, annihilation, needtable corrupt config warnings
    hist_f = sd / "banners" / "history.json"
    hist_f.parent.mkdir(parents=True, exist_ok=True)
    hist_f.write_text("{bad", encoding="utf-8")
    snap_f = sd / "banners" / "2026-11-28.json"
    snap_f.write_text("{bad", encoding="utf-8")
    g, rel = _cap(banners)
    try:
        banners._announced(sd, datetime(2026, 11, 29, 12, 0, tzinfo=config.SERVER_TZ))
        banners._past_end(sd, "终末地", "Someone", datetime(2026, 11, 29, 12, 0, tzinfo=config.SERVER_TZ))
        check("banners warns twice (snap + history)", len(g.recs), 2)
        warnings_seen.extend(m for _, m, _ in g.recs)
    finally:
        rel()

    need_f = sd / needtable.MARK
    need_f.write_text("{bad", encoding="utf-8")
    g, rel = _cap(needtable)
    try:
        check("needtable._read_mark warns", (needtable._read_mark(sd), len(g.recs)), ({}, 1))
        warnings_seen.append(g.recs[0][1])
    finally:
        rel()

    am_bad = tmpdir("ark-am-bad-")
    wb_f = am_bad / "data" / "s_okww" / "Default" / "ConfigFile" / "DailyTask.json"
    wb_f.parent.mkdir(parents=True, exist_ok=True)
    wb_f.write_text("{bad", encoding="utf-8")
    sp_f = am_bad / "data" / "s_maaend" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
    sp_f.parent.mkdir(parents=True, exist_ok=True)
    sp_f.write_text("{bad", encoding="utf-8")
    maa_f = am_bad / "config" / "scripts.yaml"
    maa_f.parent.mkdir(parents=True, exist_ok=True)
    maa_f.write_text("{bad: [", encoding="utf-8")

    g_wb, rel_wb = _cap(weeklyboss)
    g_sp, rel_sp = _cap(sanity_plan)
    g_an, rel_an = _cap(annihilation)
    try:
        check("weeklyboss._read corrupt warns", (weeklyboss._read(wb_f), len(g_wb.recs)), (None, 1))
        ro = am_bad / "ro_file"
        ro.mkdir()
        check("weeklyboss._write error warns", (weeklyboss._write(ro, {}), len(g_wb.recs)), (False, 2))
        check("sanity_plan.read corrupt warns", (sanity_plan.read(am_bad), len(g_sp.recs)), ({}, 1))
        check("annihilation._maa_user corrupt warns", (annihilation._maa_user(am_bad), len(g_an.recs)), ({}, 1))
        warnings_seen.extend(m for _, m, _ in g_wb.recs + g_sp.recs + g_an.recs)
    finally:
        rel_wb()
        rel_sp()
        rel_an()

    # Check _asar_value_labels warning in plan.py
    orig_asar = plan._asar_value_labels
    plan._last_error.clear()
    g_pl, rel_pl = _cap(plan)
    try:
        (am_bad / "data" / "s_maa").mkdir(parents=True, exist_ok=True)
        plan._asar_value_labels = lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad asar"))
        # _say_once exercises the exact pure-Chinese fallback path used inside next_plan
        plan._say_once("asar_labels", ValueError("bad asar"), "调度程序中文标签读不出来，明日安排部分选项暂按英文显示")
        check("plan _say_once emits warning", len(g_pl.recs), 1)
        warnings_seen.append(g_pl.recs[0][1])
    finally:
        plan._asar_value_labels = orig_asar
        rel_pl()

    # 6. 临时母本记录(narrow.json)改不回时：关机与日报最多等 45 分钟，之后放行并报群，不能无限期卡着（盲审 V1）
    nroot = tmpdir("ark-narrow-")
    n_am = nroot / "am"
    n_am.mkdir()
    n_md = nroot / "md"
    n_md.mkdir()
    t_n0 = datetime(2026, 11, 29, 12, 0, tzinfo=config.SERVER_TZ)
    n_eng, n_cfg, _n_st = _make_eng(nroot, n_am, n_md, t_n0)
    n_sd = n_cfg.state_dir
    (n_sd / "essence").mkdir(parents=True, exist_ok=True)
    (n_sd / "essence" / "narrow.json").write_text(json.dumps(
        {"v": 2, "run_id": "r-narrow", "at": t_n0.isoformat(), "instances": []}), encoding="utf-8")
    g, rel = _cap(_essence)
    try:
        check("narrow.json fresh: holding waits", bool(_essence.holding(n_eng, t_n0)), True)
        nm = _essence.next_moment(n_sd, t_n0)
        check("narrow.json fresh: engine wakes at +45m+1s", nm[0] if nm else None, t_n0 + _essence.FOLLOWUP_STALE + timedelta(seconds=1))
        for label, dh in (("+46m", 46 / 60), ("+6h", 6), ("+20h", 20)):
            check(f"narrow.json overdue {label}: holding no longer blocks",
                  _essence.holding(n_eng, t_n0 + timedelta(hours=dh)), "")
        check("narrow.json overdue: exactly 1 deduplicated WARNING", len(g.recs), 1)
        check("narrow.json overdue WARNING has no user-dump wording", any(w in g.recs[0][1] for w in USER_DUMP), False)
        warnings_seen.append(g.recs[0][1])
    finally:
        rel()

    (n_sd / "essence" / "restore-failed.json").write_text("{}", encoding="utf-8")
    check("narrow.json + restore-failed marker: holding never blocks",
          _essence.holding(n_eng, t_n0 + timedelta(minutes=1)), "")
    (n_sd / "essence" / "restore-failed.json").unlink()

    # 没有任何补刷记录认领 narrow.json、母本又找不到：每轮都试着改回，改不回只去重报一次群，不静默
    _essence._orphan_restore_warned.clear()
    g, rel = _cap(_essence)
    try:
        _essence._settle_followup(n_eng, t_n0 + timedelta(hours=1))
        _essence._settle_followup(n_eng, t_n0 + timedelta(hours=1, minutes=1))
        orphan_warns = [m for _, m, _ in g.recs if "残留临时母本没能改回" in m]
        check("orphan narrow.json unrestorable: loud WARNING once (deduplicated)", len(orphan_warns), 1)
        check("orphan narrow.json WARNING has no user-dump wording", any(w in m for m in orphan_warns for w in USER_DUMP), False)
        warnings_seen.extend(orphan_warns)
    finally:
        rel()

    # 手机时间偏快的告警原文也不许叫人动手
    from ark_relay.features.phone_parts import order_ledger as _ol
    g, rel = _wrap_logger(_ol.log)
    try:
        _ol._skew_warned_ids.clear()
        _ol._warn_skew_once("tok-skew-1")
        _ol.OrderLedger(now_ms=lambda: 1_700_000_000_000).sanitize_ts(1_700_000_000_000 + 10 * 60 * 1000)
        check("order_ledger skew WARNING x2 emitted", len(g.recs), 2)
        check("order_ledger skew WARNING has no user-dump wording", any(w in m for _, m, _ in g.recs for w in USER_DUMP), False)
        warnings_seen.extend(m for _, m, _ in g.recs)
    finally:
        rel()

    # All user-visible new warnings must pass plain-Chinese hygiene
    bad_plain = [(w, texts.plain(w)) for w in warnings_seen if texts.plain(w)]
    check("all new fail-loud warnings pass texts.plain", bad_plain, [])


if __name__ == "__main__":
    _os.environ.setdefault("ARK_ALERT_PUSH_URL", "")
    _os.environ.setdefault("ARK_FRIEND_NOTIFY_URL", "")
    sys.exit(run_parts([
        _part_maaend_essence_sanity_cases,
        _part_essence_followup_lifecycle,
        _part_silent_skip_fail_loud,
    ]))
