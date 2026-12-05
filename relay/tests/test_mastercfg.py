"""Master configuration convergence, MaaEnd schema/watchdog, booster switches, and essence filler."""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import logging
import os
import shutil
import sys
import types
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml

# relay/ first for every part (run_parts restores sys.path after each one)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _fakes import Log, _stub_win32

HERE = Path(__file__).resolve().parent
_NO = object()      # a write row that must be refused
# Every push channel blanked: a test never reaches WeChat / Server酱.
_NO_PUSH = dict(SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
_WIN32 = ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
          "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")


def _fix(sub: str = "") -> Path:
    from _parts import fx_dir
    return fx_dir(HERE, "fixtures") / sub


def _replay(sub: str = "") -> Path:
    from _parts import fx_dir
    return fx_dir(HERE, "replay") / sub


def _relay_env(**dirs) -> None:
    """Point the relay at test folders and blank every push channel."""
    os.environ.update(_NO_PUSH, **{k: str(v) for k, v in dirs.items()})


def _cfg_dir(automas: Path, sid: str = "sid") -> Path:
    return automas / "data" / sid / "Default" / "ConfigFile"


def _master_file(automas: Path, sid: str = "sid") -> Path:
    return _cfg_dir(automas, sid) / "mxu-MaaEnd.json"


def _put_master(doc: dict, automas: Path | None = None, sid: str = "sid", indent=None) -> Path:
    """`doc` as the MaaEnd master of an AUTO-MAS folder (a new one unless given); returns that folder."""
    automas = automas or tmpdir() / "automas"
    f = _master_file(automas, sid)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=indent), encoding="utf-8")
    return automas


def _read_master(automas: Path, sid: str = "sid") -> dict:
    return json.loads(_master_file(automas, sid).read_text(encoding="utf-8"))


def _reserve_master(value: str = "240000") -> Path:
    return _put_master({"instances": [{"id": "automas", "tasks": [
        {"taskName": "AutoStockStaple", "enabled": True, "optionValues": {
            "AutoStockReserveWuling": {"type": "input", "values": {"ReserveWuling": value}}}}]}]})


def _writes(write, read, rows) -> None:
    """Rows (label, path, value, want): want _NO = refused; a dict = those keys read back; else read back
    equal and of the same type (True is not 1)."""
    for label, path, value, want in rows:
        ok, msg = write(path, value)
        if want is _NO:
            require(label, not ok, msg)
            continue
        now = read().get(path)
        if isinstance(want, dict):
            good = isinstance(now, dict) and all(now.get(k) == v for k, v in want.items())
        else:
            good = now == want and type(now) is type(want)
        require(label, ok and good, f"{msg} / read back {now!r}")


class _Recs(logging.Handler):
    def __init__(self, level=logging.DEBUG):
        super().__init__(level)
        self.recs: list[logging.LogRecord] = []

    def emit(self, record):
        self.recs.append(record)

    def msgs(self, level=0) -> list[str]:
        return [r.getMessage() for r in self.recs if r.levelno >= level]


@contextmanager
def _caught(logger, level=logging.DEBUG):
    h = _Recs(level)
    logger.addHandler(h)
    try:
        yield h
    finally:
        logger.removeHandler(h)


class _Src:
    def fetch(self, seen):
        return []


class _Notes:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", **kw):
        self.sent.append((title, body, kw.get("alert", False)))
        return False


class _N:
    def __init__(self):
        self.sent = []

    def send(self, title, body, alert=False, **kw):
        self.sent.append((title, alert))
        return []


def _quiet_handle():
    """handle with no evidence upload and no weekly gates."""
    from ark_relay.features import handle
    handle._ship_evidence = lambda eng, rec: ""
    handle._weekly_gates = lambda eng, rec: None
    return handle


def _engine(notifier=None, *, state_dir=None, automas=None, maaend=None, undone=None, alert_key=True):
    """An Engine on test folders with nothing running and no outcome check."""
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    from ark_relay.features import handle
    cfg = Config()
    cfg.state_dir = state_dir or tmpdir()
    if automas is not None:
        cfg.automas_dir = automas
    if maaend is not None:
        cfg.maaend_dir = maaend
    e = eng_mod.Engine(cfg, source=_Src(), state=State(cfg.state_dir), notifier=notifier or _Notes())
    e._scripts_running = lambda: False
    e._script_running = lambda name: False
    e._verify_outcome = lambda r: undone
    e._archive_maaend_evidence = lambda r: None
    if alert_key:
        e._alert_key = lambda r: handle._alert_key(e, r)
    return e


def _shifts_automas(queues) -> Path:
    """An AUTO-MAS config shaped like the machine's: queues = [(name, [times], [script kinds])]."""
    root = tmpdir()
    kinds = {"MAA": ("MaaConfig", r"D:\ark\MAA"), "MaaEnd": ("MaaEndConfig", r"D:\ark\MaaEnd"),
             "OK-WW": ("OkwwConfig", r"D:\ark\okww")}
    write_mas_yaml(
        root,
        scripts=[mas_script(f"s-{k}", typ, {"Info": {"Name": k, "Path": p}}) for k, (typ, p) in kinds.items()],
        queues=[mas_queue(f"q{n}", {"Name": name, "TimeEnabled": True},
                          times=[(f"t{i}", {"Enabled": True, "Time": t}) for i, t in enumerate(times)],
                          items=[(f"i{i}", {"ScriptId": f"s-{k}"}) for i, k in enumerate(ks)])
                for n, (name, times, ks) in enumerate(queues)],
    )
    return root


_MORNING = ("早班", ["09:00"], ["MAA", "MaaEnd", "OK-WW"])


def _t(day, hh, mm, ss=0):
    from ark_relay.core.config import SERVER_TZ
    return datetime(2026, 10, day, hh, mm, ss, tzinfo=SERVER_TZ)


def _mxu_install(maaend: Path, at: datetime, version: str) -> None:
    """MXU's own log for the attempt that installed `version` at its start (real shape, 10-01)."""
    f = maaend / "debug" / f"{at:%Y-%m-%d}-1.log"
    old = f.read_text(encoding="utf-8") if f.exists() else ""
    s = at.strftime("%Y-%m-%d %H:%M:%S")
    f.write_text(old + "\n".join([
        f"{s} INFO  [App] 检测到待安装更新: {version}",
        f"{s} INFO  [App] 开始安装更新: D:/ark/maaend/cache\\11002.zip -> D:\\ark\\maaend",
        f"{s} INFO  [App] 更新安装完成",
        f"{s} INFO  [App] 已清除待安装更新信息",
    ]) + "\n", encoding="utf-8")


def _success(day, run, start, minutes):
    from ark_relay.core.config import RunRecord
    return RunRecord(run_id=f"2026-10-{day:02d}/endfield/MaaEnd-{run}", script="MaaEnd", user="endfield",
                     started=start, finished=start + timedelta(minutes=minutes), ok=True, failed_tasks=[],
                     raw={"maaend_result": "Success!"})


def _restart(day, run, start, raw=None):
    from ark_relay.core.config import RunRecord
    return RunRecord(run_id=f"2026-10-{day:02d}/endfield/MaaEnd-{run}", script="MaaEnd", user="endfield",
                     started=start, finished=start + timedelta(seconds=30), ok=False,
                     failed_tasks=["赠送干员礼物", "据点交易", "日常奖励领取"],
                     raw=dict(raw or {}, maaend_result="MaaEnd 部分任务执行失败: 🎁赠送干员礼物"))


def _make_maaend_schema():
    """MXU's own cacheTaskEnabledForController and a load + save of the master's flags."""
    def cache_task_enabled_for_controller(cache, controller_name, enabled: bool):
        if not controller_name:
            return cache
        return {**(cache if isinstance(cache, dict) else {}), controller_name: enabled}

    def mxu_load_save_flags(doc: dict) -> dict:
        out = json.loads(json.dumps(doc))
        for inst in out.get("instances") or []:
            for t in inst.get("tasks") or []:
                cache = cache_task_enabled_for_controller(
                    t.get("enabledByController"), inst.get("controllerName"), t.get("enabled"))
                if cache is None:
                    t.pop("enabledByController", None)
                else:
                    t["enabledByController"] = cache
        return out

    return types.SimpleNamespace(cache_task_enabled_for_controller=cache_task_enabled_for_controller,
                                 mxu_load_save_flags=mxu_load_save_flags)


def _part_mastercfg_main():
    """Read and write the Endfield (MaaEnd) and Wuthering Waves (OK-WW) masters."""
    from ark_relay.core import mastercfg

    automas = _put_master({"instances": [{"tasks": [
        {"taskName": "AutoEssence", "enabled": True, "optionValues": {
            "AutoEssenceDoOverride": {"type": "switch", "value": True},
            "AutoEssenceObtainMode": {"type": "select", "caseName": "ObtainScaling1"},
            "AutoEssenceChooseLocation": {"type": "checkbox", "caseNames": ["VFTheHub"]},
            "AutoEssenceRepeatCount": {"type": "input", "values": {"AutoEssenceRepeatCountValue": "5"}},
        }},
        {"taskName": "AutoCollect", "enabled": False, "optionValues": {}},
    ]}]})
    cfgdir = _cfg_dir(automas)
    (cfgdir / "DailyTask.json").write_text(json.dumps({
        "Which to Farm": "Simulation Challenge", "Material Selection": "Shell Credit",
        "Which Forgery Challenge to Farm": 1, "Which Tacet Suppression to Farm": 1}), encoding="utf-8")
    (cfgdir / "NightmareNestTask.json").write_text(
        json.dumps({"Only Farm These Nests": "落渊南丘"}, ensure_ascii=False), encoding="utf-8")
    maaend = automas.parent / "maaend"
    (maaend / "tasks").mkdir(parents=True)
    (maaend / "locales" / "interface").mkdir(parents=True)
    (maaend / "tasks" / "AutoEssence.json").write_text("""{
    // 带注释的 JSON，解析器要能吃掉这一行；task 是数组，照真文件的形状写
    "task": [{"name": "AutoEssence", "label": "$task.AutoEssence.label",
              "option": ["AutoEssenceDoOverride", "AutoEssenceObtainMode",
                         "AutoEssenceChooseLocation", "AutoEssenceRepeatCount"]}],
    "option": {
        "AutoEssenceDoOverride": {"type": "switch",
            "label": "$option.AutoEssenceDoOverride.label"},
        "AutoEssenceObtainMode": {"type": "select",
            "label": "$option.AutoEssenceObtainMode.label",
            "cases": [{"name": "Discard", "label": "$a"},
                      {"name": "ObtainScaling1", "label": "$b"},
                      {"name": "ObtainScaling2", "label": "$c"}]},
        "AutoEssenceChooseLocation": {"type": "checkbox", "label": "$loc",
            "cases": [{"name": "VFTheHub", "label": "$global.region.TheHub"},
                      {"name": "WLQingboStockade", "label": "$global.region.QingboStockade"}]},
        "AutoEssenceRepeatCount": {"type": "input", "label": "$cnt"}
    }
}""", encoding="utf-8")
    (maaend / "locales" / "interface" / "zh_cn.json").write_text(json.dumps({
        "task.AutoEssence.label": "🎱基质刷取",
        "option.AutoEssenceDoOverride.label": "使用刻写券",
        "option.AutoEssenceObtainMode.label": "领取方式",
        "a": "不领取（仅刷素材）", "b": "单倍领取", "c": "双倍领取",
        "loc": "地区选择", "cnt": "循环执行",
        "global.region.TheHub": "枢纽区", "global.region.QingboStockade": "清波寨",
    }, ensure_ascii=False), encoding="utf-8")
    AE = "AutoEssence/AutoEssence"
    print("=== 1. 终末地：读母本 ===")
    got = mastercfg.read_maaend(automas, maaend)
    for label, table, key, want in (
            ("刻写券开关读得到", "values", AE + "DoOverride", True),
            ("刻写券用官方中文名", "labels", AE + "DoOverride", "使用刻写券"),
            ("领取方式给出三个候选且是中文", "options", AE + "ObtainMode",
             [["不领取（仅刷素材）", "Discard"], ["单倍领取", "ObtainScaling1"], ["双倍领取", "ObtainScaling2"]]),
            ("地区是多选，值是列表", "values", AE + "ChooseLocation", ["VFTheHub"]),
            ("地区中文名走 $global.region 引用", "options", AE + "ChooseLocation",
             [["枢纽区", "VFTheHub"], ["清波寨", "WLQingboStockade"]]),
            ("循环次数按输入框读，保持字符串", "values", AE + "RepeatCount", "5"),
            ("任务开关读得到", "values", "AutoCollect/@enabled", False)):
        v = got[table].get(key)
        require(label, v == want and type(v) is type(want), repr(v))
    print("\n=== 2/3. 终末地：写母本；该拒绝的要拒绝 ===")
    _writes(lambda p, v: mastercfg.write_maaend(automas, maaend, p, v),
            lambda: mastercfg.read_maaend(automas, maaend)["values"], (
        ("关掉刻写券，回读为假", AE + "DoOverride", False, False),
        ("改成双倍领取", AE + "ObtainMode", "ObtainScaling2", "ObtainScaling2"),
        ("次数写进输入框且仍是字符串", AE + "RepeatCount", 9, "9"),
        ("任务开关能开回来", "AutoCollect/@enabled", True, True),
        ("不存在的任务→拒绝", "NoSuchTask/@enabled", True, _NO),
        ("不存在的选项→拒绝", "AutoEssence/NoSuchOption", 1, _NO),
        ("没声明过的取值→拒绝", AE + "ObtainMode", "ObtainScaling9", _NO),
        ("地区一个都不选→拒绝（脚本会直接结束）", AE + "ChooseLocation", [], _NO),
        ("地区里混进没声明的→拒绝", AE + "ChooseLocation", ["VFNowhere"], _NO)))
    print("\n=== 4. 鸣潮：读写母本 ===")
    okww = automas.parent / "okww"
    src = okww / "data" / "apps" / "ok-ww" / "working" / "src" / "task"
    src.mkdir(parents=True)
    (src / "DailyTask.py").write_text(
        "        self.support_tasks = ['Tacet Suppression', 'Forgery Challenge', 'Simulation Challenge']\n",
        encoding="utf-8")
    (src / "TacetTask.py").write_text("        self.structure = [4, 5, 5, 7]\n", encoding="utf-8")
    (src / "ForgeryTask.py").write_text("        self.structure = [5, 5, 5, 5]\n", encoding="utf-8")
    got = mastercfg.read_okww(automas, None)
    require("体力刷什么读得到", got["values"].get("DailyTask.json/Which to Farm") == "Simulation Challenge")
    require("残象聚落点位是只读的",
            got["readonly"].get("NightmareNestTask.json/Only Farm These Nests") == "落渊南丘")
    ok, msg = mastercfg.write_okww(automas, "NightmareNestTask.json/Only Farm These Nests", "全部")
    require("只读项→拒绝（死命令：只刷落渊南丘）", not ok, msg)
    ok, msg = mastercfg.write_okww(automas, "DailyTask.json/Not A Key", 1)
    require("不存在的键→拒绝", not ok, msg)
    WF, FC, TS = ("DailyTask.json/Which to Farm", "DailyTask.json/Which Forgery Challenge to Farm",
                  "DailyTask.json/Which Tacet Suppression to Farm")
    read_ww = lambda: mastercfg.read_okww(automas, None)["values"]  # noqa: E731
    _writes(lambda p, v: mastercfg.write_okww(automas, p, v, okww), read_ww, (
        ("序号写进去且保持整数", FC, 3, 3),
        ("Which to Farm: a value OK-WW does not list -> refused", WF, "Tacet Supression", _NO)))
    require("... and the file is unchanged", read_ww()[WF] == "Simulation Challenge")
    _writes(lambda p, v: mastercfg.write_okww(automas, p, v, okww), read_ww, (
        ("Which to Farm: a listed value is written", WF, "Forgery Challenge", "Forgery Challenge"),
        ("Which to Farm: back to Simulation Challenge", WF, "Simulation Challenge", "Simulation Challenge"),
        *((f"{k} = {v}: written", k, v, v) for k, good in ((TS, (1, 21)), (FC, (1, 20))) for v in good)))
    for key, bad in ((TS, (0, 22)), (FC, (0, 21))):
        for v in bad:
            ok, msg = mastercfg.write_okww(automas, key, v, okww)
            require(f"{key} = {v}: refused", not ok and "已拒绝" in msg, msg)
    (src / "ForgeryTask.py").write_text("        self.structure = [5, 5, 5, 5, 5]\n", encoding="utf-8")
    ok, msg = mastercfg.write_okww(automas, FC, 25, okww)
    require("the bound is read from OK-WW's own source (a fifth region: 25 accepted)", ok, msg)
    ok, msg = mastercfg.write_okww(automas, FC, 3)
    require("source unreadable: refuses instead of guessing a stale bound",
            not ok and "读不到 OK-WW 自己的列表" in msg, msg)
    mastercfg.write_okww(automas, FC, 3, okww)
    print("\n=== 5. OK-WW: a config file that exists but cannot be read is said once ===")
    getattr(mastercfg, "_last_error", {}).clear()
    daily = mastercfg.okww_file(automas, "DailyTask.json")
    nest = mastercfg.okww_file(automas, "NightmareNestTask.json")
    good = {daily: daily.read_text(encoding="utf-8"), nest: nest.read_text(encoding="utf-8")}
    with _caught(mastercfg.log, logging.WARNING) as g:
        nest.write_text("{broken", encoding="utf-8")
        got = mastercfg.read_okww(automas, None)
        require("corrupt read-only file -> the rest still read, its rows absent (shape unchanged)",
                got["values"].get("DailyTask.json/Which to Farm") is not None
                and "NightmareNestTask.json/Only Farm These Nests" not in got["readonly"])
        require("corrupt read-only file -> one WARNING naming it",
                len(g.recs) == 1 and "NightmareNestTask.json" in g.msgs()[0], f"{len(g.recs)} said")
        # (what breaks / is mended before the read, label, WARNINGs said by then, the newest names)
        for brk, mend, label, n, name in (
                ((), (), "same condition again -> no second WARNING", 1, None),
                ((daily,), (), "a second file breaks -> its own WARNING", 2, "DailyTask.json"),
                ((), (daily, nest), "readable again -> no WARNING", 2, None),
                ((nest,), (), "broken again after a good read -> WARNING again", 3, None)):
            for f in brk:
                f.write_text("{broken", encoding="utf-8")
            for f in mend:
                f.write_text(good[f], encoding="utf-8")
            mastercfg.read_okww(automas, None)
            require(label, len(g.recs) == n and (name is None or name in g.msgs()[-1]), f"{len(g.recs)} said")
        nest.write_text(good[nest], encoding="utf-8")


def _part_mastercfg_jsonc_strings():
    """MaaEnd definitions are JSONC: comments and trailing commas go, string contents stay."""
    import re

    from ark_relay.core import mastercfg

    FX = _fix("maaend-v2.32-autostock")
    src = '{"a": "x,}", "b": "\\\\d{6,}", "c": [1, 2, ], // note\n "d": {"e": 1, },}'
    got = json.loads(mastercfg._strip_jsonc(src))
    require("「,}」 inside a string is kept", got["a"] == "x,}", repr(got["a"]))
    require("a regex quantifier {6,} inside a string is kept", got["b"] == "\\d{6,}", repr(got["b"]))
    require("trailing commas outside strings are dropped", got["c"] == [1, 2] and got["d"] == {"e": 1})

    rule = mastercfg._maaend_defs(FX)[0]["AutoStockReserveWuling"]["inputs"][0]["verify"]
    require("AutoStockReserveWuling's verify rule is upstream's", rule.endswith("\\d{6,})$"), rule)
    require("MaaEnd's own rule accepts 12000000", bool(re.fullmatch(rule, "12000000")))

    automas = _reserve_master()
    ok, msg = mastercfg.write_maaend(automas, FX, "AutoStockStaple/AutoStockReserveWuling", "12000000")
    require("write 12000000 is accepted", ok, msg)
    doc = json.loads(mastercfg.maaend_master(automas).read_text(encoding="utf-8"))
    landed = doc["instances"][0]["tasks"][0]["optionValues"]["AutoStockReserveWuling"]["values"]["ReserveWuling"]
    require("12000000 is in the master copy", landed == "12000000", landed)
    ok, msg = mastercfg.write_maaend(automas, FX, "AutoStockStaple/AutoStockReserveWuling", "1000")
    require("write 1000 (below the rule) is refused", not ok, msg)

    walked: list[str] = []
    real_strip = mastercfg._strip_jsonc
    mastercfg._strip_jsonc = lambda t: (walked.append(t), real_strip(t))[1]
    try:
        d5 = tmpdir()
        plain = d5 / "plain.json"
        plain.write_text('{"url": "https://x/a,]", "re": "\\\\d{6,}", "n": [1, 2]}', encoding="utf-8")
        jsonc = d5 / "jsonc.json"
        jsonc.write_text('{"a": false // 不购买\n, "b": [1, /* x */ 2, ], }', encoding="utf-8")
        got_plain, n_plain = mastercfg.jsonc(plain), len(walked)
        got_jsonc = mastercfg.jsonc(jsonc)
        require("a plain JSON file is not walked", n_plain == 0, f"walked {n_plain}")
        require("a plain JSON file reads as JSON", got_plain == {"url": "https://x/a,]", "re": "\\d{6,}", "n": [1, 2]},
                repr(got_plain))
        require("a JSONC file is walked and reads back", len(walked) == 1 and got_jsonc == {"a": False, "b": [1, 2]},
                repr(got_jsonc))
        got_jsonc["b"].append(99)
        cached = mastercfg.jsonc(jsonc)
        require("JSONC 缓存命中不重走 json5 且返回独立副本",
                len(walked) == 1 and cached == {"a": False, "b": [1, 2]}, f"walked={len(walked)} got={cached!r}")
        jsonc.write_text('{"a": true, // 已改盘\n "b": [3, 4, ], }', encoding="utf-8")
        updated = mastercfg.jsonc(jsonc)
        require("JSONC 文件改盘后缓存自动失效并读回新值",
                len(walked) == 2 and updated == {"a": True, "b": [3, 4]}, f"walked={len(walked)} got={updated!r}")
        files = sorted(FX.rglob("*.json"))
        same = [f.name for f in files if mastercfg.jsonc(f) == json.loads(real_strip(f.read_text(encoding="utf-8")))]
        require("every fixture definition reads the same as through the walker", len(same) == len(files) > 0,
                f"{len(same)}/{len(files)}")
    finally:
        mastercfg._strip_jsonc = real_strip


def _part_mastercfg_protocolspace():
    """The phone can read and write MaaEnd's ProtocolSpace (the other sanity sink)."""
    from ark_relay.core import mastercfg

    DEFS = _fix("maaend-protocolspace-v2.30.0-rc.1")
    days = [f"ProtocolSpaceSchedule{d}" for d in
            ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]
    sel = lambda case: {"type": "select", "caseName": case}  # noqa: E731
    automas = _put_master({"instances": [{"tasks": [
        {"taskName": "ProtocolSpace", "enabled": False, "optionValues": {
            "ProtocolSpaceSchedule": {"type": "checkbox", "caseNames": days},
            **{k: sel(v) for k, v in (
                ("ProtocolSpaceTeamChoose", "ProtocolSpaceTeamChooseDefault"), ("ProtocolSpaceMode", "ByCount"),
                ("ProtocolSpaceSuccessCount", "ProtocolSpaceSuccessCountUnlimited"),
                ("ProtocolSpaceFailedCount", "ProtocolSpaceFailedCount3"),
                ("ProtocolSpaceTab", "OperatorProgression"), ("OperatorProgression", "OperatorEXP"),
                ("OperatorEXPRewardsSetOption", "CognitiveCarriers"), ("ProtocolSpaceLevel", "ProtocolSpaceLevel05"),
                ("SkillUpRewardsSetOption", "Protohedron"), ("PromotionsRewardsSetOption", "Protoset"),
                ("WeaponProgression", "WeaponEXP"), ("CrisisDrills", "AdvancedProgression1"))},
        }}]}]})
    maaend = automas.parent / "maaend"
    shutil.copytree(DEFS, maaend)
    # Every option ProtocolSpace.json itself defines (AutoFight* sub-options live in another file).
    shown = list(mastercfg.jsonc(DEFS / "tasks" / "ProtocolSpace.json")["option"])
    print("=== 1. read ===")
    got = mastercfg.read_maaend(automas, maaend)
    v, o, lb = got["values"], got["options"], got["labels"]
    missing = [k for k in shown if f"ProtocolSpace/{k}" not in v]
    require("every shown item has a value (defaults for keys not in the master yet)", not missing, f"missing {missing}")
    bad = [k for k in got["untranslated"] if k.startswith("ProtocolSpace/")]
    require("every item has its official Chinese name", not bad, f"untranslated {bad}")
    require("task switch reads off", v.get("ProtocolSpace/@enabled") is False)
    require("task label is MaaEnd's own", lb.get("ProtocolSpace/@enabled") == "⚔️协议空间",
            repr(lb.get("ProtocolSpace/@enabled")))
    ops = dict((val, name) for name, val in o.get("ProtocolSpace/OperatorProgression") or [])
    require("T-Creds is a choice under operator progression, with a Chinese name",
            "T-Creds" in ops and ops["T-Creds"] != "T-Creds", repr(ops))
    tabs = [val for _, val in o.get("ProtocolSpace/ProtocolSpaceTab") or []]
    require("three tabs", tabs == ["OperatorProgression", "WeaponProgression", "CrisisDrills"], repr(tabs))
    # Not in the master and no declared default: the value is unknown, the choices still reach the page.
    require("weapon tune A/B offered although the master lacks it",
            [val for _, val in o.get("ProtocolSpace/WeaponTuneRewardsSetOption") or []] == ["CastDie", "HeavyCastDie"],
            repr(o.get("ProtocolSpace/WeaponTuneRewardsSetOption")))
    for k in ("ProtocolSpaceFailedCount", "ProtocolSpaceObtainModeClaim", "SupplyPlanLimits",
              "ProtocolSpaceSpMedicationExpireWithinDays", "ProtocolSpaceTeamChoose"):
        require(f"{k} is on the page too", f"ProtocolSpace/{k}" in v)
    sp = v.get("ProtocolSpace/SupplyPlanLimits") or {}
    boxes = dict((name, lab) for lab, name in got["inputs"].get("ProtocolSpace/SupplyPlanLimits") or [])
    require("supply limits: 15 boxes with their defaults",
            len(sp) == 15 and sp.get("SupplyPlanLimit_T_CREDS") == "3580000", repr(sp)[:200])
    require("supply limit labels are plain Chinese, no icon markup",
            boxes.get("SupplyPlanLimit_T_CREDS") == "折金票" and not any("![" in x for x in boxes.values()),
            repr(boxes)[:200])
    kids = got["children"]
    require("mode TargetInventory opens the claim mode and the limits",
            kids.get("ProtocolSpace/ProtocolSpaceMode", {}).get("TargetInventory")
            == ["ProtocolSpace/ProtocolSpaceObtainModeClaim", "ProtocolSpace/SupplyPlanLimits"],
            repr(kids.get("ProtocolSpace/ProtocolSpaceMode")))
    require("a switch's children are keyed true/false", "true" in kids.get("ProtocolSpace/AutoFightSetting", {}),
            repr(kids.get("ProtocolSpace/AutoFightSetting")))
    require("roots are the task's own top-level options",
            got["roots"].get("ProtocolSpace") == [
                "ProtocolSpace/ProtocolSpaceSchedule", "ProtocolSpace/AutoFightSetting",
                "ProtocolSpace/ProtocolSpaceTeamChoose", "ProtocolSpace/ProtocolSpaceMode"],
            repr(got["roots"].get("ProtocolSpace")))
    print("\n=== 2. write ===")
    P = "ProtocolSpace/"
    _writes(lambda p, val: mastercfg.write_maaend(automas, maaend, p, val),
            lambda: mastercfg.read_maaend(automas, maaend)["values"], (
        ("switch the line to T-Creds, read back", P + "OperatorProgression", "T-Creds", "T-Creds"),
        ("turn the task on, read back", P + "@enabled", True, True),
        ("a key the master lacks is created from the definition and written",
         P + "ProtocolSpaceObtainMode", "ObtainScaling1", "ObtainScaling1"),
        ("a key with no declared default is created holding a declared value",
         P + "WeaponTuneRewardsSetOption", "HeavyCastDie", "HeavyCastDie"),
        ("an undeclared value on a missing-default key is still refused", P + "CrisisDrills", "AdvancedProgression9", _NO),
        ("a value the definition does not declare is refused", P + "OperatorProgression", "Gold", _NO),
        ("one supply limit box written, the others keep their defaults", P + "SupplyPlanLimits",
         {"SupplyPlanLimit_T_CREDS": "5000000"}, {"SupplyPlanLimit_T_CREDS": "5000000", "SupplyPlanLimit_CAST_DIE": "45"}),
        ("a box value failing the declared pattern is refused", P + "SupplyPlanLimits",
         {"SupplyPlanLimit_T_CREDS": "lots"}, _NO),
        ("a box the definition does not declare is refused", P + "SupplyPlanLimits", {"SupplyPlanLimit_GOLD": "1"}, _NO),
        ("a switch takes the text false as false", P + "AutoFightSetting", "false", False),
        ("a switch refuses anything but true/false", P + "AutoFightSetting", "maybe", _NO)))
    ov = _read_master(automas)["instances"][0]["tasks"][0]["optionValues"]
    require("the file itself holds T-Creds", ov["OperatorProgression"] == sel("T-Creds"), repr(ov["OperatorProgression"]))


def _part_maaend_controller_cache():
    """Every relay write of a MaaEnd task's switch leaves the master as MXU's UI saves it."""
    ms = _make_maaend_schema()
    from ark_relay.core import mastercfg
    from ark_relay.features import makeup, sanity_plan

    FX = _fix("maaend-v2.33-essence")
    MASTER = json.loads((FX / "master-1016.json").read_text(encoding="utf-8"))
    CTRL = "Win32-Front"

    def put_master(doc: dict) -> Path:
        return _put_master(doc, tmpdir(), indent=2)

    def task_of(doc: dict, name: str) -> dict:
        return next(t for t in doc["instances"][0]["tasks"] if t.get("taskName") == name)

    def flags(doc: dict) -> list:
        return [(t.get("taskName"), t.get("enabled"), t.get("enabledByController"))
                for inst in doc.get("instances") or [] for t in inst.get("tasks") or []]

    def check_written(label: str, root: Path, touched: list[str], untouched: dict) -> None:
        """Touched tasks are consistent and survive an MXU load + save; the others are as they were."""
        doc = _read_master(root)
        saved = ms.mxu_load_save_flags(doc)
        for name in touched:
            t = task_of(doc, name)
            cache = t.get("enabledByController")
            require(f"[{label}] {name}: cache is a dict", isinstance(cache, dict), cache)
            require(f"[{label}] {name}: enabled == enabledByController[{CTRL}]",
                    isinstance(cache, dict) and cache.get(CTRL) is t.get("enabled"), (t.get("enabled"), cache))
            st = task_of(saved, name)
            require(f"[{label}] {name}: an MXU load + save changes no flag",
                    (st.get("enabled"), st.get("enabledByController")) == (t.get("enabled"), cache),
                    (st.get("enabledByController"), cache))
        for name, was in untouched.items():
            require(f"[{label}] {name} left as it was", task_of(doc, name) == was, task_of(doc, name))

    def section_fixture() -> None:
        saved = ms.mxu_load_save_flags(MASTER)
        ps = task_of(MASTER, "ProtocolSpace")
        require("[fixture] ProtocolSpace enabled=False, cache {Win32-Front: true}",
                (ps["enabled"], ps["enabledByController"]) == (False, {CTRL: True}))
        require("[fixture] AutoEssence cache is a bare true", task_of(MASTER, "AutoEssence")["enabledByController"] is True)
        require("[fixture] an MXU load + save of it would rewrite those two",
                [n for (n, *_a), b in zip(flags(MASTER), flags(saved), strict=True) if tuple(_a) != b[1:]]
                == ["ProtocolSpace", "AutoEssence"], flags(saved))

    def section_port() -> None:
        port = ms.cache_task_enabled_for_controller
        require("[port] bare boolean -> dict", port(True, CTRL, False) == {CTRL: False})
        require("[port] missing -> dict", port(None, CTRL, True) == {CTRL: True})
        require("[port] other controllers kept", port({"ADB": False, CTRL: True}, CTRL, False) == {"ADB": False, CTRL: False})
        require("[port] no controller name -> cache as it was", port(True, None, False) is True and port(None, "", True) is None)
        setter = mastercfg.set_maaend_enabled
        for cache in ("<absent>", None, True, False, {}, {CTRL: True}, {CTRL: False}, {"ADB": True}, {"ADB": False, CTRL: True}):
            for ctrl in (CTRL, None, ""):
                for on in (True, False):
                    for was in (True, False):
                        t = {"taskName": "X", "enabled": was}
                        if cache != "<absent>":
                            t["enabledByController"] = json.loads(json.dumps(cache))
                        before = json.loads(json.dumps(t))
                        changed = setter(t, on, ctrl)
                        want_cache = port(before.get("enabledByController"), ctrl, on)
                        want = {"taskName": "X", "enabled": on}
                        if want_cache is not None or "enabledByController" in before:
                            want["enabledByController"] = want_cache
                        if t != want or changed != (t != before):
                            require(f"[port] setter == port (cache={cache!r} ctrl={ctrl!r} {was}->{on})", False,
                                    (t, want, changed))
                            return
        require("[port] setter == port on every cache shape, controller and value", True)

    def section_write_maaend() -> None:
        root = put_master(MASTER)
        keep = {n: task_of(MASTER, n) for n in ("AutoEssence", "DailyRewards")}
        for label, name, on, untouched in (("on", "ProtocolSpace", True, keep), ("off", "ProtocolSpace", False, keep),
                                           ("bare", "AutoEssence", False, {"DailyRewards": keep["DailyRewards"]})):
            ok, msg = mastercfg.write_maaend(root, FX, f"{name}/@enabled", on)
            require(f"[write_maaend {label}] {name} accepted", ok, msg)
            check_written(f"write_maaend {label}", root, [name], untouched)

    def section_sanity_plan() -> None:
        root = put_master(MASTER)
        before = _master_file(root).read_bytes()
        ok, msg = sanity_plan.set_plan(root, "Essence")
        require("[sanity_plan] the plan already in force: no write (a stale cache alone is no change)",
                ok and _master_file(root).read_bytes() == before, msg)
        keep = {"DailyRewards": task_of(MASTER, "DailyRewards")}
        ok, msg = sanity_plan.set_plan(root, "OperatorProgression", "T-Creds")
        require("[sanity_plan] switch to ProtocolSpace accepted", ok, msg)
        check_written("sanity_plan ProtocolSpace", root, ["ProtocolSpace", "AutoEssence"], keep)
        doc = _read_master(root)
        require("[sanity_plan] ProtocolSpace on, AutoEssence off",
                (task_of(doc, "ProtocolSpace")["enabled"], task_of(doc, "AutoEssence")["enabled"]) == (True, False))
        ok, msg = sanity_plan.set_plan(root, "Essence")
        require("[sanity_plan] switch back to essence accepted", ok, msg)
        check_written("sanity_plan Essence", root, ["ProtocolSpace", "AutoEssence"], keep)

    def section_makeup() -> None:
        def stash_run(run, enabled, cache, first=True):
            doc = json.loads(json.dumps(MASTER))
            entry = {"taskName": makeup.STASH, "enabled": enabled, "enabledByController": cache, "optionValues": {}}
            doc["instances"][0]["tasks"].insert(0 if first else len(doc["instances"][0]["tasks"]), entry)
            root = put_master(doc)
            cfg = types.SimpleNamespace(automas_dir=root, state_dir=tmpdir(), maaend_dir=FX)
            before = _master_file(root).read_bytes()
            changed, why = makeup.stash_first(cfg, run, makeup.datetime(2026, 10, 17, 4, 0, tzinfo=makeup.SERVER_TZ))
            return doc, root, cfg, before, changed, why

        doc, root, cfg, _b, changed, why = stash_run("run-1", False, True, first=False)
        keep = {n: task_of(doc, n) for n in ("ProtocolSpace", "AutoEssence", "DailyRewards")}
        require("[makeup] 存放背包 switched on and moved first", changed and why == "", (changed, why))
        check_written("makeup bare", root, [makeup.STASH], keep)
        makeup.restore(cfg)
        require("[makeup] restore puts the original flags back", flags(_read_master(root)) == flags(doc))
        # On and first already: nothing written (another controller's copy is MXU's; a stale copy is no change).
        for run, cache, label in (("run-2", {"ADB": False, CTRL: True}, "other controller's copy kept"),
                                  ("run-3", True, "with a bare-true copy")):
            _d, root, _c, before, changed, why = stash_run(run, True, cache)
            require(f"[makeup] on and first {label}: nothing written",
                    not changed and why == "" and _master_file(root).read_bytes() == before, (changed, why))
        _d, root4, _c, _b, changed, why = stash_run("run-4", True, {"ADB": True, CTRL: False})
        require("[makeup] this controller's copy off: written", changed and why == "", (changed, why))
        check_written("makeup ctrl-off", root4, [makeup.STASH], keep)
        st = task_of(_read_master(root4), makeup.STASH)
        require("[makeup] the other controller's entry is kept", st["enabledByController"] == {"ADB": True, CTRL: True},
                st["enabledByController"])

    for section in (section_fixture, section_port, section_write_maaend, section_sanity_plan, section_makeup):
        try:
            section()
        except Exception as exc:  # noqa: BLE001
            require(f"{section.__name__} ran", False, f"{type(exc).__name__}: {exc}")


def _part_maaend_defs_228():
    """The phone page must show Chinese names and real choices on MaaEnd v2.28; dead tasks are pruned safely."""
    import re

    from ark_relay.core import mastercfg
    from ark_relay.core import texts as _tx

    HAN = re.compile(r"[一-鿿]")
    FX = _fix("maaend228")
    root = tmpdir()
    automas = root / "AUTO-MAS"
    os.environ["ARK_STATE_DIR"] = str(root / "state")      # backups go there (config.backup_file)
    baks = root / "state" / "backups" / "mxu-MaaEnd.json"

    def _master(tasks):
        _put_master({"instances": [{"tasks": tasks}]}, automas, sid="x")

    cf = _cfg_dir(automas, "x")
    # The master as it was that night: AutoEssence without the two new booster keys, plus the orphan.
    _master([
        {"taskName": "AutoEssence", "enabled": True, "optionValues": {
            "AutoEssenceDoOverride": {"type": "switch", "value": False},
            "AutoEssenceObtainMode": {"type": "select", "caseName": "ObtainScaling1"},
            "AutoEssenceRepeatCount": {"type": "input", "values": {"AutoEssenceRepeatCountValue": "99"}},
            "AutoEssenceChooseLocation": {"type": "checkbox", "caseNames": ["WLSwordVaultDale"]},
            "EssenceFilterAfterBattle": {"type": "switch", "value": True},
        }},
        {"taskName": "AutoUseSpMedication", "enabled": True, "optionValues": {
            "AutoUseSpMedicationExpireWithinDays": {"type": "select", "caseName": "Days3"}}},
        {"taskName": "AutoCollect", "enabled": True, "optionValues": {
            "AutoCollectRoutes": {"type": "checkbox", "caseNames": ["Route1"]},
            "AutoCollectSchedule": {"type": "checkbox", "caseNames": ["AutoCollectScheduleMonday"]}}},
    ])
    r = mastercfg.read_maaend(automas, FX)
    K = "AutoEssence/AutoEssenceSpMedicationExpireWithinDays"
    print("[每一项都要有中文名——原始键名出现在手机上就是失败]")
    check("没有一项是英文键名", {k: v for k, v in r["labels"].items() if not HAN.search(v or "")}, {})
    check("没有列进「没翻译」的", r.get("untranslated"), [])
    for k in ("AutoEssence/AutoEssenceObtainMode", "AutoEssence/AutoUseSpMedication", K, "AutoCollect/AutoCollectSchedule"):
        check(f"{k} 是选择项，有可选值", bool(r["options"].get(k)), True)
    check("加强剂窗口的可选值就是 MaaEnd 定义的那五档",
          [v for _, v in r["options"].get(K, [])], ["All", "Days10", "Days7", "Days3", "Days1"])
    check("可选值的名字也是中文", all(HAN.search(lb) for lb, _ in r["options"].get(K, [])), True)
    check("配置里还没有的项按定义默认值显示", r["values"].get(K), "Days3")
    check("孤儿任务", r.get("orphans"), ["AutoUseSpMedication"])
    check("孤儿任务的设置不再当成活的展示", any(k.startswith("AutoUseSpMedication/") for k in r["values"]), False)
    print("\n[写：只认定义里的值；定义声明了的项可以按默认形状建出来]")
    _writes(lambda p, v: mastercfg.write_maaend(automas, FX, p, v),
            lambda: mastercfg.read_maaend(automas, FX)["values"], (
        ("不认识的值被拒", K, "Days99", _NO),
        ("All 写进去了，回读是 All", K, "All", "All"),
        ("定义里没有的项仍然拒绝造", "AutoEssence/不存在的项", "x", _NO)))

    def prune(fx):
        with _caught(mastercfg.log) as g:
            removed, note = mastercfg.prune_maaend_orphans(automas, fx)
        return removed, note, [(x.levelno, x.getMessage()) for x in g.recs], \
            [(getattr(x, "ark_alarm", None) or (None,))[0] for x in g.recs]
    print("\n[死条目要清掉——但要两个独立信号都说它死了才动手]")
    removed, note, recs, titles = prune(FX)
    check("清掉的正是那一条", removed, ["AutoUseSpMedication"])
    check("删了就 WARNING（报群），点名删了哪一项、原来开着",
          [lv for lv, m in recs if "AutoUseSpMedication（开着）" in m and "删掉" in m], [logging.WARNING])
    check("删了的那条以自己的标题进群（「🧹 终末地配置清掉了死条目」）", _tx.MAAEND_PRUNED in titles, True)
    check("话里说清清了什么、备份在哪", "AutoUseSpMedication" in note and "-orphans.bak" in note, True)
    check("清完不再是孤儿", mastercfg.read_maaend(automas, FX).get("orphans"), [])
    check("别的任务一个没少",
          sorted(t["taskName"] for t in _read_master(automas, "x")["instances"][0]["tasks"]), ["AutoCollect", "AutoEssence"])
    check("再跑一遍什么都不做", mastercfg.prune_maaend_orphans(automas, FX), ([], ""))
    check("备份文件在状态目录里", bool(list(baks.glob("mxu-MaaEnd.json.*-orphans.bak"))), True)
    check("ConfigFile 里一份备份都没留（AUTO-MAS 会整个拷这个文件夹）", sorted(p.name for p in cf.glob("*.bak*")), [])
    # CreditShoppingN2 is declared by a file that only parses with the full JSONC stripper.
    _master([{"taskName": "CreditShoppingN2", "enabled": True, "optionValues": {}},
             {"taskName": "__MXU_WEBHOOK__", "enabled": True, "optionValues": {}}])
    check("定义里有的不算孤儿（CreditShoppingN2）", mastercfg.read_maaend(automas, FX).get("orphans"), [])
    check("不会误删", mastercfg.prune_maaend_orphans(automas, FX)[0], [])
    print("\n[绝不删 MaaEnd 还定义着的：定义看不全就不动，WARNING 说明原因]")

    def fx_copy():
        d = tmpdir() / "maaend"
        shutil.copytree(FX, d)
        return d

    ORPHAN = {"taskName": "AutoUseSpMedication", "enabled": False, "optionValues": {}}
    _master([dict(ORPHAN)])
    removed, note, recs, _ti = prune(FX)
    check("关着的残留照样清掉", removed, ["AutoUseSpMedication"])
    check("关着的删了也 WARNING（每次删都报群），写明原来关着",
          [lv for lv, m in recs if "AutoUseSpMedication（关着）" in m and "删掉" in m], [logging.WARNING])

    fx = fx_copy()    # a definition file that does not parse but names the candidate: it may still be defined
    (fx / "tasks" / "CreditShopping.json").write_text('{ "task": [ {"name": "AutoUseSpMedication"} ] <<< not json',
                                                      encoding="utf-8")
    _master([dict(ORPHAN, enabled=True)])
    removed, note, recs, _ti = prune(fx)
    check("读不了的定义文件里提到它：不删", removed, [])
    check("不删也 WARNING（报群），说明为什么", [lv for lv, m in recs if "没有删" in m and "CreditShopping.json" in m],
          [logging.WARNING])
    check("说明里点名是哪个文件", "CreditShopping.json" in note and "AutoUseSpMedication" in note, True)
    check("母本一个字没动", _read_master(automas, "x")["instances"][0]["tasks"], [dict(ORPHAN, enabled=True)])

    fx = fx_copy()    # interface.json unreadable: the fallback glob may miss files
    (fx / "interface.json").write_text("{ broken", encoding="utf-8")
    _master([dict(ORPHAN, enabled=True)])
    removed, note = mastercfg.prune_maaend_orphans(automas, fx)
    check("定义清单读不了：不删、说明原因", (removed, "interface.json" in note), ([], True))
    fx = fx_copy()    # a listed definition file that exists but cannot be opened
    (fx / "tasks" / "PuzzleSolver.json").unlink()
    (fx / "tasks" / "PuzzleSolver.json").mkdir()
    _master([dict(ORPHAN, enabled=True)])
    removed, note = mastercfg.prune_maaend_orphans(automas, fx)
    check("定义文件打不开：不删、说明是哪个", (removed, "PuzzleSolver.json" in note), ([], True))


def _part_maaend_migrate_options():
    """The master config must be rewritten when MaaEnd changes an option's format."""
    from ark_relay.core import mastercfg

    FIX = _fix("maaend-2026-09-10")
    d = tmpdir()
    maaend = d / "maaend"      # only the two task files that matter, listed in interface.json like the real one
    (maaend / "tasks" / "AutoEssence").mkdir(parents=True)
    shutil.copy(FIX / "tasks" / "AutoCollect.json", maaend / "tasks" / "AutoCollect.json")
    shutil.copy(FIX / "tasks" / "AutoEssence" / "AutoEssence.json", maaend / "tasks" / "AutoEssence" / "AutoEssence.json")
    iface = json.loads((FIX / "interface.json").read_text(encoding="utf-8"))
    iface["import"] = ["tasks/AutoCollect.json", "tasks/AutoEssence/AutoEssence.json"]
    (maaend / "interface.json").write_text(json.dumps(iface), encoding="utf-8")
    automas = d / "automas"
    master = _master_file(automas, "59da8762")
    master.parent.mkdir(parents=True)
    shutil.copy(FIX / "master-before.json", master)
    os.environ["ARK_STATE_DIR"] = str(d / "state")      # backups go there (config.backup_file)
    baks = d / "state" / "backups" / "mxu-MaaEnd.json"

    def task(doc, name):
        return next(t for t in doc["instances"][0]["tasks"] if t.get("taskName") == name)

    before = json.loads(master.read_text(encoding="utf-8"))
    old_routes = set(task(before, "AutoCollect")["optionValues"]["AutoCollectRoutes"]["caseNames"])
    check("样本确实还是旧写法", "AutoCollectRoutes" in task(before, "AutoCollect")["optionValues"])
    mastercfg._last_error.pop("migrate_ask", None)
    with _caught(mastercfg.log, logging.WARNING) as g:
        changes, note = mastercfg.migrate_maaend_options(automas, maaend)
    warns = g.msgs()
    print("\n".join("    " + c for c in changes))
    check("有改动", bool(changes))
    after = json.loads(master.read_text(encoding="utf-8"))
    ac = task(after, "AutoCollect")["optionValues"]
    print("\n[自动采集：一份路线表拆成两个区域，勾的还是那些]")
    check("旧键没了", "AutoCollectRoutes" not in ac and "AutoCollectCommonRoutes" not in ac)
    valley = set(ac["AutoCollectValleyIVRareRoutes"]["caseNames"])
    wuling = set(ac["AutoCollectWulingRareRoutes"]["caseNames"])
    check("四号谷地的稀有路线 = 原来勾的 ∩ 该区域的", valley, {"Route4", "Route5", "Route6", "Route13", "Route14"})
    check("武陵的稀有路线 = 原来勾的 ∩ 该区域的", wuling, {f"Route{i}" for i in (1, 2, 3, 7, 8, 9, 10, 11, 12, 15, 16, 17)})
    check("两边合起来一条不少", valley | wuling, old_routes)
    check("原来没勾普通路线，现在也不勾", ac["AutoCollectValleyIVCommonRoutes"]["caseNames"], [])
    check("区域开关打开", ac["AutoCollectValleyIV"]["value"] and ac["AutoCollectWuling"]["value"])
    check("新加的 AutoCollectMode 不替用户编默认值，改为报群提醒",
          ("AutoCollectMode" not in ac, any("中继不替你挑" in w and "AutoCollectMode" in w for w in warns)), (True, True))
    check("值的写法和 MaaEnd 自己存的一样", ac["AutoCollectValleyIVRareRoutes"]["type"], "checkbox")
    print("\n[基质刷取：地点还是藏剑谷/清波寨，新增项不擅自编默认值]")
    ae = task(after, "AutoEssence")["optionValues"]
    check("地点没被动", ae["AutoEssenceChooseLocation"]["caseNames"], ["WLSwordVaultDale", "WLQingboStockade"])
    check("新增的 AutoEssenceMenu / AutoUseSpMedication 不编默认值，由提醒列出",
          ("AutoEssenceMenu" not in ae, "AutoUseSpMedication" not in ae,
           any("AutoEssenceMenu" in w and "AutoUseSpMedication" in w for w in warns)), (True, True, True))
    check("死键 SelectInputLanguage 去掉", "EssenceFilterAfterBattleSelectInputLanguage" not in ae)
    check("次数 99 没被动", ae["AutoEssenceRepeatCount"]["values"]["AutoEssenceRepeatCountValue"], "99")
    print("\n[不该碰的]")
    mxu = lambda doc: [t for t in doc["instances"][0]["tasks"] if t["taskName"].startswith("__")]  # noqa: E731
    check("定义文件不在索引里的任务（CreditShoppingN2）原样",
          task(after, "CreditShoppingN2")["optionValues"], task(before, "CreditShoppingN2")["optionValues"])
    check("MXU 自己的 __ 任务原样", mxu(after), mxu(before))
    check("任务数不变", len(after["instances"][0]["tasks"]), len(before["instances"][0]["tasks"]))
    check("留了备份，在状态目录里", bool(list(baks.glob("mxu-MaaEnd.json.*-migrate.bak"))))
    check("ConfigFile 里一份备份都没留", sorted(p.name for p in master.parent.glob("*.bak*")), [])
    check("说明是人话，带备份名", "备份" in note and "按原意改写" in note)
    print("\n[界面的「最近关闭」历史也不能留旧键——MaaEnd 每次加载都会拿它报警]")

    def in_history(doc, pred):
        return any(pred(t) for e in doc.get("recentlyClosed") or [] for t in e.get("tasks") or [])

    check("原样本里确实有带旧键的历史", in_history(before, lambda t: "AutoCollectRoutes" in (t.get("optionValues") or {})))
    for key in ("AutoCollectRoutes", "AutoEssenceChallengeMode"):
        check(f"改完历史里没有 {key}", in_history(after, lambda t, k=key: k in (t.get("optionValues") or {})), False)
    check("定义没读到的任务（SellProduct）那条历史不动", in_history(after, lambda t: t.get("taskName") == "SellProduct"))
    check("说明里提到了清历史", "最近关闭" in note)
    check("再跑一次：幂等", mastercfg.migrate_maaend_options(automas, maaend), ([], ""))


def _part_maaend_migrate_stock_switch():
    """自动囤货's buy lists must survive MaaEnd turning them from checkbox into switch."""
    from ark_relay.core import mastercfg

    FIX = _fix("maaend-2026-10-10")
    KEYS = ("AutoStockBuyDailyGoodsValleyIV", "AutoStockBuyStockFactoryGoodsValleyIV",
            "AutoStockBuyCulturalGoodsValleyIV", "AutoStockBuyDailyGoodsWuling",
            "AutoStockBuyStockFactoryGoodsWuling", "AutoStockBuyCulturalGoodsWuling")

    def stock(doc):
        return next(t for t in doc["instances"][0]["tasks"] if t.get("taskName") == "AutoStockStaple")["optionValues"]

    def setup(master_doc: dict):
        d = tmpdir()
        maaend = d / "maaend"
        (maaend / "tasks").mkdir(parents=True)
        shutil.copy(FIX / "AutoStockStaple.json", maaend / "tasks" / "AutoStockStaple.json")
        (maaend / "interface.json").write_text(json.dumps({"import": ["tasks/AutoStockStaple.json"]}), encoding="utf-8")
        (maaend / "locales" / "interface").mkdir(parents=True)
        shutil.copy(FIX / "zh_cn-AutoStockStaple.json", maaend / "locales" / "interface" / "zh_cn.json")
        automas = _put_master(master_doc, d / "automas", sid="59da8762")
        os.environ["ARK_STATE_DIR"] = str(d / "state")      # backups go there (config.backup_file)
        return automas, maaend, _master_file(automas, "59da8762"), d

    before = json.loads((FIX / "master-before.json").read_text(encoding="utf-8"))
    picks = {k: stock(before)[k]["caseNames"] for k in KEYS}
    check("样本确实还是旧写法（6 项都是多选）", all(stock(before)[k]["type"] == "checkbox" for k in KEYS))
    automas, maaend, master, d = setup(before)
    changes, note = mastercfg.migrate_maaend_options(automas, maaend)
    print("\n".join("    " + c for c in changes))
    after = json.loads(master.read_text(encoding="utf-8"))
    ov = stock(after)
    print("\n[6 个清单：开关按有没有勾设，勾的物品原样搬到 …Items]")
    check("6 项都改了", len(changes), 6)
    for k in KEYS:
        check(f"{k} 是开关", ov[k]["type"], "switch")
        check(f"{k} 开关 = 原来有没有勾", ov[k]["value"], bool(picks[k]))
        check(f"{k}Items = 原来勾的", ov[k + "Items"], {"type": "checkbox", "caseNames": picks[k]})
    check("谷地工业货品原来一样没勾 → 关（不再买探测器、罗盘）", ov["AutoStockBuyStockFactoryGoodsValleyIV"]["value"], False)
    check("谷地日用只勾了雅各布遗产", ov["AutoStockBuyDailyGoodsValleyIVItems"]["caseNames"], ["JakubsLegacy"])
    print("\n[不该碰的]")
    same = ("AutoStockStapleValleyIV", "AutoStockStapleWuling", "AutoStockStapleSchedule")
    check("限购数量原样", {k: v for k, v in ov.items() if k.endswith("Limit")},
          {k: v for k, v in stock(before).items() if k.endswith("Limit")})
    check("区域开关、排班原样", {k: ov[k] for k in same}, {k: stock(before)[k] for k in same})
    check("定义不在索引里的任务（DailyRewards）原样", after["instances"][0]["tasks"][1], before["instances"][0]["tasks"][1])
    baks = d / "state" / "backups" / "mxu-MaaEnd.json"
    check("留了原样备份，在状态目录里",
          [json.loads(p.read_text(encoding="utf-8")) for p in baks.glob("mxu-MaaEnd.json.*-migrate.bak")], [before])
    check("ConfigFile 里一份备份都没留", sorted(p.name for p in master.parent.glob("*.bak*")), [])
    check("说明是人话，带备份名", "备份" in note and "改成了开关" in note)
    check("说明用游戏里的中文名", "四号谷地稳定物资购买 · 工业货品：改成了开关，设为关（原来一样都没勾）" in note)
    check("说明里没有英文键名", "AutoStockBuy" in note, False)
    check("再跑一次：幂等", mastercfg.migrate_maaend_options(automas, maaend), ([], ""))
    print("\n[勾了新清单里没有的物品：不猜，原样留着让核对去报]")
    odd = json.loads(json.dumps(before))
    stock(odd)["AutoStockBuyDailyGoodsValleyIV"]["caseNames"] = ["JakubsLegacy", "NoSuchItem"]
    automas, maaend, master, _d = setup(odd)
    changes, _ = mastercfg.migrate_maaend_options(automas, maaend)
    ov = stock(json.loads(master.read_text(encoding="utf-8")))
    check("那一项不动", ov["AutoStockBuyDailyGoodsValleyIV"], {"type": "checkbox", "caseNames": ["JakubsLegacy", "NoSuchItem"]})
    check("其余 5 项照迁", len(changes), 5)


def _part_maaend_migrate_unread_defs():
    """migrate_maaend_options does not drop a live value because a definition file was unreadable."""
    from ark_relay.core import mastercfg

    IFACE = '{"import": ["tasks/AutoCollect.json", "tasks/StashBackpack.json"]}'

    def run(stash_text: str, interface: str = IFACE):
        automas = _put_master({"instances": [{"id": "automas", "tasks": [
            {"taskName": "AutoCollect", "enabled": True, "optionValues": {
                "AutoCollectMode": {"type": "select", "caseName": "Always"},
                "StashBackpackMode": {"type": "select", "caseName": "Deposit"},
                "OldDeadKey": {"type": "switch", "value": True}}}]}]})
        maaend = automas.parent / "maaend"
        (maaend / "tasks").mkdir(parents=True)
        (maaend / "interface.json").write_text(interface, encoding="utf-8")
        (maaend / "tasks" / "AutoCollect.json").write_text(json.dumps({
            "task": [{"name": "AutoCollect", "option": ["AutoCollectMode", "StashBackpackMode"]}],
            "option": {"AutoCollectMode": {"type": "select", "cases": [{"name": "Always"}]}}}), encoding="utf-8")
        (maaend / "tasks" / "StashBackpack.json").write_text(stash_text, encoding="utf-8")
        changes, note = mastercfg.migrate_maaend_options(automas, maaend)
        return changes, note, _read_master(automas)["instances"][0]["tasks"][0]["optionValues"]

    GOOD = json.dumps({"option": {"StashBackpackMode": {"type": "select", "cases": [{"name": "Deposit"}]}}})
    BROKEN = GOOD[:-1] + " oops"           # StashBackpack.json does not parse but names its option

    changes, note, vals = run(GOOD)
    require("every definition read: OldDeadKey is removed", "OldDeadKey" not in vals, note)
    require("... StashBackpackMode is kept", "StashBackpackMode" in vals, note)
    changes, note, vals = run(BROKEN)
    require("StashBackpack.json does not parse: StashBackpackMode is not deleted", "StashBackpackMode" in vals, repr(vals))
    require("the migration refuses and names the file", not changes and "StashBackpack.json" in note, note)
    require("nothing else is rewritten either", "OldDeadKey" in vals, repr(vals))
    changes, note, vals = run(GOOD, interface="{broken")
    require("refuses when MaaEnd's own file list (interface.json) cannot be read",
            not changes and "interface.json" in note and "OldDeadKey" in vals, note)
    print("[the AUTO-MAS instance, not just the first one]")
    doc = {"instances": [{"id": "other", "tasks": [{"taskName": "T", "x": 1}]},
                         {"id": "automas", "tasks": [{"taskName": "T", "x": 2}]}]}
    require("picks id automas", (mastercfg._maaend_task(doc, "T") or {}).get("x") == 2)
    require("no automas: the first",
            (mastercfg._maaend_task({"instances": [{"tasks": [{"taskName": "T", "x": 3}]}]}, "T") or {}).get("x") == 3)


def _part_maaend_name_mismatch():
    """When AUTO-MAS cannot name a renamed MaaEnd task, the relay judges by MaaEnd's own log."""
    from _parts import fx_dir
    from ark_relay.core import collector

    REAL_0906 = (fx_dir(HERE, "gamesim") / "corpus" / "maaend" / "v3-0906-automas-misjudged" / "automas" / "history"
                 / "2026-09-06" / "endfield" / "MaaEnd-05-40-21")
    REAL_0918 = _fix("maaend-2026-09-18") / "MaaEnd-05-26-03"
    log_0906 = REAL_0906.with_suffix(".log").read_text(encoding="utf-8")
    lines_0906 = log_0906.splitlines(keepends=True)
    # What the test leans on, from the real file.
    assert "结束进程" not in log_0906 and "关闭游戏" not in log_0906, "the real 09-06 log has no closing task"
    assert log_0906.count("任务开始: ") == 16 and log_0906.count("任务完成: ") == 16 and "任务失败" not in log_0906
    CUT = next(i for i, ln in enumerate(lines_0906) if "任务开始: 🛒据点交易" in ln) + 1
    assert "任务完成: 🛒据点交易" not in "".join(lines_0906[:CUT])
    closing = "[2026-09-06 09:59:50] 任务开始: ❌关闭游戏（PC）\n[2026-09-06 09:59:55] 任务完成: ❌关闭游戏（PC）\n"
    root = tmpdir()

    def rec(day, stem, result, log):
        """A record: `result` is AUTO-MAS's json (a Path to copy, or its maaend_result), `log` a Path or text."""
        d = root / day / "endfield"
        d.mkdir(parents=True, exist_ok=True)
        if isinstance(result, Path):
            shutil.copy2(result, d / f"{stem}.json")
        else:
            (d / f"{stem}.json").write_text(json.dumps({"maaend_result": result}, ensure_ascii=False), encoding="utf-8")
        if isinstance(log, Path):
            shutil.copy2(log, d / f"{stem}.log")
        else:
            (d / f"{stem}.log").write_text(log, encoding="utf-8")
        return collector.parse_record(d / f"{stem}.json", root)

    J, L = REAL_0906.with_suffix(".json"), REAL_0906.with_suffix(".log")
    verdict = lambda r: (r.ok, r.failed_tasks)  # noqa: E731
    closed = None
    for label, day, stem, result, log, get, want in (
            ("09-06 05:40 real record, no closing task -> stays failed", "2026-09-06", "MaaEnd-05-40-21", J, L,
             verdict, (False, ["SellProduct"])),
            ("closing task completed at the end -> booked done", "2026-09-06", "MaaEnd-05-40-22", J,
             log_0906 + closing, verdict, (True, [])),
            ("the real log cut where 据点交易 started: a task never ended is not cleared", "2026-09-06",
             "MaaEnd-06-14-25", "MaaEnd 部分任务执行失败: SellProduct", "".join(lines_0906[:CUT]), lambda r: r.ok, False),
            ("a listed display name that never started keeps the failure (no closing task)", "2026-09-06",
             "MaaEnd-06-20-00", "MaaEnd 部分任务执行失败: ⚔️协议空间", L, verdict, (False, ["协议空间"])),
            ("09-18 05:26 a real 「任务失败: 🎱基质刷取」 stays a failure", "2026-09-18", "MaaEnd-05-26-03",
             REAL_0918.with_suffix(".json"), REAL_0918.with_suffix(".log"), verdict, (False, ["基质刷取"])),
            ("AUTO-MAS's 模拟器启动失败 stub: transitional, its reason kept", "2026-09-06", "MaaEnd-06-51-56",
             "[自动采集] 模拟器启动失败", "模拟器启动失败, 无日志记录\n", lambda r: (r.transitional, r.failed_tasks),
             (True, ["模拟器启动失败"]))):
        r = rec(day, stem, result, log)
        check(label, get(r) if r else None, want)
        closed = closed or (r if stem == "MaaEnd-05-40-22" else None)
    check("records the name AUTO-MAS could not look up", closed and closed.raw.get("maaend_name_mismatch"), ["SellProduct"])
    print("\n[re-judging a closed history.db entry moves towards done]")
    rid_dir = root / "2026-09-06" / "rid-closed"
    rid_dir.mkdir(parents=True, exist_ok=True)
    (rid_dir / "0.log").write_text(log_0906 + closing, encoding="utf-8")
    old_entry = {"run_id": "2026-09-06/endfield/MaaEnd-05-40-22", "script": "MaaEnd", "ok": False,
                 "failed_tasks": ["SellProduct"],
                 "raw": {"automas_record_id": "rid-closed", "maaend_result": "MaaEnd 部分任务执行失败: SellProduct"}}
    fresh = collector.refresh_raw(old_entry, root)
    check("the closed entry booked failed is re-judged done", (fresh.get("ok"), fresh.get("failed_tasks")), (True, []))
    old_bad = {"run_id": "2026-09-18/endfield/MaaEnd-05-26-03", "script": "MaaEnd", "ok": False,
               "failed_tasks": ["基质刷取"], "raw": {}}
    check("a real failure is not re-judged done", bool(collector.refresh_raw(old_bad, root).get("ok")), False)


def _part_maaend_phone_page_beta5():
    """The phone page must show the per-region gathering lists MaaEnd v2.28.0-beta.5 uses."""
    import re

    from ark_relay.core import mastercfg

    HAN = re.compile(r"[一-鿿]")
    FX = _fix("maaend-2026-09-10")
    automas = tmpdir() / "AUTO-MAS"
    _master_file(automas, "x").parent.mkdir(parents=True)
    _master_file(automas, "x").write_text((FX / "master-before.json").read_text(encoding="utf-8"), encoding="utf-8")
    mastercfg.migrate_maaend_options(automas, FX)
    r = mastercfg.read_maaend(automas, FX)
    A = "AutoCollect/"
    VALLEY_RARE = ["Route4", "Route5", "Route6", "Route13", "Route14"]
    print("[新格式的每一项都在页上，而且都是中文名]")
    for opt in ("AutoCollectSchedule", "AutoCollectMode", "AutoCollectValleyIV",
                "AutoCollectValleyIVRareRoutes", "AutoCollectValleyIVCommonRoutes",
                "AutoCollectWuling", "AutoCollectWulingRareRoutes", "AutoCollectWulingCommonRoutes"):
        check(f"{opt} 有值", A + opt in r["values"], True)
        check(f"{opt} 有中文名", bool(HAN.search(r["labels"].get(A + opt) or "")), True)
    check("没有列进「没翻译」的", [k for k in r.get("untranslated") or [] if k.startswith(A)], [])
    check("旧的 AutoCollectRoutes 不再出现", A + "AutoCollectRoutes" in r["values"], False)
    print("\n[路线清单是可勾选的，名字带材料名，勾选保留原样]")
    choices = lambda k: [v for _, v in r["options"][A + k]]  # noqa: E731
    check("四号谷地稀有路线的可选值", choices("AutoCollectValleyIVRareRoutes"), VALLEY_RARE)
    check("武陵稀有路线的可选值", choices("AutoCollectWulingRareRoutes"),
          [f"Route{i}" for i in (1, 2, 3, 7, 8, 9, 10, 11, 12, 15, 16, 17)])
    check("路线名写着材料", all("：" in lb for lb, _ in r["options"][A + "AutoCollectWulingRareRoutes"]), True)
    check("采集模式有两档", choices("AutoCollectMode"), ["Always", "TargetInventory"])
    for label, k, want in (("四号谷地勾的还是原来那几条", "AutoCollectValleyIVRareRoutes", VALLEY_RARE),
                           ("一般采集物没勾", "AutoCollectWulingCommonRoutes", []),
                           ("地区开关是布尔", "AutoCollectWuling", True),
                           ("采集模式当前是按勾选路线", "AutoCollectMode", "Always")):
        check(label, r["values"][A + k], want)
    print("\n[页上改了能写回去]")
    _writes(lambda p, v: mastercfg.write_maaend(automas, FX, p, v),
            lambda: mastercfg.read_maaend(automas, FX)["values"], (
        ("勾一条一般路线，回读是那一条", A + "AutoCollectWulingCommonRoutes", ["CommonRoute3"], ["CommonRoute3"]),
        ("换采集模式", A + "AutoCollectMode", "TargetInventory", "TargetInventory"),
        ("关掉一个地区，回读关了", A + "AutoCollectValleyIV", False, False),
        ("不存在的路线被拒", A + "AutoCollectWulingRareRoutes", ["Route99"], _NO)))


def _part_maaend_schedule_skip():
    """A task MaaEnd skips by its weekday schedule is reported as skipped, not done."""
    from ark_relay.features.collector_maaend import parse_maaend_log

    r = parse_maaend_log(_replay("2026-09-05/endfield/MaaEnd-05-27-42.log"))
    require("skipped gathering is not listed as done", "自动采集" not in (r.get("tasks_done") or []),
            repr(r.get("tasks_done")))
    require("... it is listed as skipped with its weekday",
            (r.get("maaend_tasks_skipped") or {}).get("自动采集") == "周六", repr(r.get("maaend_tasks_skipped")))
    require("the old gathering key is kept", r.get("maaend_collect_skipped") == "周六", repr(r.get("maaend_collect_skipped")))
    ps = tmpdir() / "ps.log"
    ps.write_text("[2026-09-27 09:45:11.071] 任务开始: ⚔️协议空间\n"
                  "[2026-09-27 09:45:11.154] 现在游戏时间是周二，根据执行周期跳过任务\n"
                  "[2026-09-27 09:45:11.221] 任务完成: ⚔️协议空间\n", encoding="utf-8")
    p = parse_maaend_log(ps)
    require("skipped 协议空间 is not listed as done", "协议空间" not in (p.get("tasks_done") or []), repr(p.get("tasks_done")))
    require("... it is listed as skipped", (p.get("maaend_tasks_skipped") or {}).get("协议空间") == "周二",
            repr(p.get("maaend_tasks_skipped")))
    require("... and no 「刷 协议空间 ×0」 farming section", not p.get("maaend_farm"), repr(p.get("maaend_farm")))
    full = parse_maaend_log(_fix("maaend-farm-drops/2026-09-27.log"))
    require("a run that really farmed is unchanged", full.get("maaend_farm") == "协议空间"
            and "协议空间" in (full.get("tasks_done") or []) and not full.get("maaend_tasks_skipped"),
            repr((full.get("maaend_farm"), full.get("maaend_tasks_skipped"))))


def _part_maaend_skipped_report():
    """The daily report says a weekday-skipped MaaEnd task was skipped: not done, not missing."""
    from ark_relay.core import ledger as core
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features.collector_maaend import parse_maaend_log

    def ent(raw: dict) -> dict:
        st = datetime(2026, 9, 6, 9, 41, tzinfo=SERVER_TZ)
        return {"run_id": "2026-09-06/endfield/MaaEnd-05-40-21", "script": "MaaEnd", "user": "u", "ok": True,
                "started": st.isoformat(), "finished": (st + timedelta(minutes=14)).isoformat(),
                "duration_known": True, "transitional": False, "failed_tasks": [],
                "raw": raw, "drops": {}, "recruits": {}, "sanity": None, "sanity_full_at": ""}

    p = tmpdir() / "MaaEnd-05-40-21.log"
    p.write_text("[2026-09-06 09:41:39.529] 任务开始: 🎁赠送干员礼物\n"
                 "[2026-09-06 09:44:06.485] 任务完成: 🎁赠送干员礼物\n"
                 "[2026-09-06 09:51:43.971] 任务开始: 🛒据点交易\n"
                 "[2026-09-06 09:53:39.232] 任务完成: 🛒据点交易\n"
                 "[2026-09-06 09:53:40.071] 任务开始: ⚔️协议空间\n"
                 "[2026-09-06 09:53:40.154] 现在游戏时间是周二，根据执行周期跳过任务\n"
                 "[2026-09-06 09:53:40.221] 任务完成: ⚔️协议空间\n"
                 "[2026-09-06 09:53:41.000] 任务开始: 📅日常奖励领取\n"
                 "[2026-09-06 09:55:00.000] 任务完成: 📅日常奖励领取\n", encoding="utf-8")
    raw = parse_maaend_log(p)
    require("parser: 协议空间 skipped on 周二", raw.get("maaend_tasks_skipped") == {"协议空间": "周二"},
            repr(raw.get("maaend_tasks_skipped")))
    # The three tasks that ran have a task-end picture each (done needs game evidence).
    raw = dict(raw, tasks_shot=["赠送干员礼物", "据点交易", "日常奖励领取"])
    _title, body = core.format_daily("2026-09-06", [ent(raw)])
    require("the report says it was skipped by schedule, with the weekday", "按排班跳过、没有做：协议空间（今天周二）" in body, body)
    require("... and does not list it as done or farmed",
            "做了 赠送干员礼物、据点交易、日常奖励领取" in body and "刷 协议空间" not in body, body)
    foot = core.daily_footnote([ent(raw)])
    require("the daily list does not count it", "协议空间" not in foot and "据点交易" in foot, foot)
    # 自动采集 keeps its own sentence, said once (not again in the generic one).
    _t3, b3 = core.format_daily("2026-09-05", [ent(parse_maaend_log(_replay("2026-09-05/endfield/MaaEnd-05-27-42.log")))])
    require("a skipped 自动采集 keeps its own sentence", "自动采集 今天周六不是采集日" in b3, b3)
    require("... and is not repeated in the generic one", "按排班跳过、没有做：自动采集" not in b3, b3)


def _part_maaend_write_readback():
    """write_maaend reads back the very item it wrote and compares it with what it wrote."""
    from ark_relay.core import mastercfg

    FX = _fix("maaend-v2.32-autostock")
    PATH = "AutoStockStaple/AutoStockReserveWuling"

    def write(path, value, mangle=None):
        """write_maaend on a fresh master; `mangle` = (old, new) turns what lands on disk into something else."""
        real = mastercfg.atomic_write_text
        if mangle:
            mastercfg.atomic_write_text = lambda p, text, **k: Path(p).write_text(text.replace(*mangle), encoding="utf-8")
        try:
            return mastercfg.write_maaend(_reserve_master(), FX, path, value)
        finally:
            mastercfg.atomic_write_text = real

    ok, msg = write(PATH, "240001")
    require("write 240001 succeeds, the answer shows the value read back", ok and msg.endswith("'240000' → '240001'"), msg)
    ok, msg = write(PATH, "240001", ('"240001"', '"240000"'))
    require("a read-back that differs from the write is not a success", not ok, msg)
    ok, msg = write("AutoStockStaple/@enabled", False)
    require("switching the task off succeeds and says so", ok and msg.endswith("True → False"), msg)
    ok, msg = write("AutoStockStaple/@enabled", False, ('"enabled": false', '"enabled": true'))
    require("a task switch that reads back unchanged is not a success", not ok, msg)


_CRASH = "Exception 0xc0000005 0x0 0xffffffffffffffff 0x7ffc630b5456"
_PID = 21260
_ALL_UP = [("System", 4), ("Endfield.exe", 18800), ("MaaEnd.exe", _PID),
           ("go-service.exe", 21932), ("cpp-algo.exe", 21940), ("python.exe", 9000)]
_DEFAULT = object()


def _scripts_snap(*rows):
    """AUTO-MAS's runtime snapshot holding these (script, status) rows."""
    return {"tasks": [{"task": {"scripts": {"order": [{"uid": f"s{i}"} for i in range(len(rows))], "data": {
        f"s{i}": {"info": {"name": n, "status": s}} for i, (n, s) in enumerate(rows)}}}}]}


_WD_RUNNING = _scripts_snap(("MAA", "完成"), ("OK-WW", "异常"), ("MaaEnd", "运行"))


class _Rig:
    """One MaaEnd watchdog with every outside thing replaced; `drop_killed`: an ended process is gone."""

    def __init__(self, notes=None, *, snap=_DEFAULT, procs=_ALL_UP, kill_ok=True, active=True, paths=None,
                 state_dir=None, drop_killed=False):
        from _fakes import Notes2
        from ark_relay.features import maaend_watchdog
        self.t, self.lines, self.stamp = 1000.0, 0, "2026-10-01 15:20:00"
        self.snap = _WD_RUNNING if snap is _DEFAULT else snap
        self.procs, self.kill_ok, self.drop_killed = list(procs), kill_ok, drop_killed
        self.killed, self.images = [], []
        self.notes = notes or Notes2()
        self.debug = tmpdir() / "debug"
        self.debug.mkdir()
        self.stderr = self.debug / "go-service.stderr.log"
        self.stderr.write_text("", encoding="utf-8")
        agent = str(self.debug.parent / "agent")
        self.paths = paths if paths is not None else {21932: os.path.join(agent, "go-service.exe"),
                                                       21940: os.path.join(agent, "cpp-algo.exe")}
        self.dog = maaend_watchdog.Watchdog(
            self.notes, self.debug, clock=lambda: self.t, snapshot=lambda: self.snap,
            processes=lambda: list(self.procs), kill=self._kill, plugin_paths=lambda: self.paths,
            active=active, state_dir=state_dir)

    def _kill(self, pid, image):
        self.killed.append(pid)
        self.images.append(image)
        if not self.kill_ok:
            return False, "退出码 128"
        if self.drop_killed:
            self.procs = [p for p in self.procs if p[1] != pid]
        return True, ""

    def step(self, seconds, *, new_lines=0, stamp=None):
        """Let `seconds` pass, with `new_lines` appended to maafw.log meanwhile."""
        self.t += seconds
        self.lines += new_lines
        self.stamp = stamp or self.stamp
        return self.dog.tick(self.lines, self.stamp)

    def run_for(self, seconds, every=60, **kw):
        return [r for _ in range(int(seconds // every)) if (r := self.step(every, **kw))]

    def crash(self, lines=40, then=60, dump=_CRASH + "\n"):
        """Run fine 4 minutes, then go-service dumps a crash."""
        self.run_for(240, new_lines=lines)
        self.stderr.write_text(dump, encoding="utf-8")
        if then:
            self.step(then)


def _watchdog_agreement(Rig, MAAEND_PID, RUNNING, texts, collect_watch):
    """#187 (11-20): MaaEnd held at the 「协议更新」 dialog (called from _part_maaend_watchdog_main)."""
    print("\n[11-20 (#187)：开屏停在「协议更新」窗口——日志一直在写，第二个任务开头又读到就结束 MaaEnd]")

    class Agree(Rig):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.seen = self.logged_out = 0

        def step(self, seconds, *, new_lines=40, stamp=None, seen=0, logged_out=0):
            self.t += seconds
            self.lines += new_lines
            self.seen += seen
            self.logged_out += logged_out
            return self.dog.tick(self.lines, self.stamp, self.seen, self.logged_out)

        def steps(self, *plan):
            """(seconds, seen) pairs; returns the last tick's answer."""
            got = None
            for seconds, seen in plan:
                got = self.step(seconds, seen=seen)
            return got

    def new_pid(r):
        r.procs = [(n, (p + 100 if n.lower() == "maaend.exe" else p)) for n, p in r.procs]

    r = Agree()
    r.steps((60, 0), (30, 1), (30, 0))                 # 09:34:28 the dialog read
    check("只读到一次：不动", (r.killed, r.notes.sent), ([], []))
    r.run_for(240)
    check("日志一直在写：老的 10 分钟判据不会出手", r.killed, [])
    got = r.step(30, seen=1)                            # 09:40:03 read again at the next task's start
    check("隔 5 分多钟又读到：结束 MaaEnd（没碰游戏）", (got, r.killed[:1]), (texts.MAAEND_STUCK_KILLED, [MAAEND_PID]))
    _title, body, alert = r.notes.sent[0]
    check("一条群报警，说清是协议窗口、要人点同意", (len(r.notes.sent), alert, "协议更新" in body, "点「同意」" in body),
          (1, True, True, True))
    check("正文是人话", texts.plain(body), [])
    r = Agree()
    r.steps((60, 1), (30, 0), (40, 1))
    check("隔 70 秒又读到：结束（不用等任务失败）", r.killed[:1], [MAAEND_PID])
    r = Agree()
    r.steps((60, 1), (20, 1))
    check("20 秒内读到两次（同一屏）：还不算", r.killed, [])
    r.run_for(600)
    check("之后再没读到、也没任务失败（有人点了同意）：不动", r.killed, [])
    print("\n[AUTO-MAS 重试拉起的下一个 MaaEnd 又停在那儿：照样结束，每结束一个报一条]")
    r = Agree()
    r.steps((60, 1), (70, 1))
    new_pid(r)
    r.steps((30, 0), (30, 1), (70, 1))
    check("两个 MaaEnd 都结束了", [p for p in r.killed if p in (MAAEND_PID, MAAEND_PID + 100)], [MAAEND_PID, MAAEND_PID + 100])
    check("每结束一个 MaaEnd 报一条（不压）", len(r.notes.sent), 2)
    print("\n[上一个 MaaEnd 读到过、这个只读到一次：不算到这个头上]")
    r = Agree()
    r.step(60, seen=1)
    r.snap = {"tasks": []}                              # that MaaEnd finished
    r.step(30)
    r.snap = RUNNING
    r.step(40, seen=1)
    r.run_for(300)
    check("新的一趟只读到一次：不动", r.killed, [])
    print("\n[跨进程防误杀：旧 PID 读一次后退出，新 PID 刚起读一次，绝不误杀]")
    r = Agree()
    r.steps((30, 0), (1, 1))                            # PID 1000 seen, then a sighting at t=1031
    new_pid(r)
    r.step(63, seen=1)                                  # new PID's first sighting 63 s later
    check("新 PID 刚起首次读弹窗：绝不继承旧 PID 读数误杀", r.killed, [])
    r = Agree()
    r.step(30, seen=1)
    saved_procs = list(r.procs)
    r.procs = [(n, p) for n, p in saved_procs if n.lower() != "maaend.exe"]
    r.step(30)                                          # pid is None clears sightings
    r.procs = saved_procs
    r.step(65, seen=1)
    check("MaaEnd 退出过后再起只读一次：不误杀", r.killed, [])
    print("\n[被挤下线弹「登录认证已失效」：隔 60 秒以上再读到同样提前结束]")
    r = Agree()
    r.step(60, logged_out=1)
    r.step(70, logged_out=1)
    check("被挤下线也提前结束 MaaEnd", r.killed[:1], [MAAEND_PID])
    check("报警写明登录认证已失效且过人话检查",
          ("登录认证已失效" in r.notes.sent[0][1], texts.plain(r.notes.sent[0][1])), (True, []))
    # A logged-out run gets its make-up again: the alarm must not say otherwise nor promise a re-login.
    out_reason, agree_reason = texts.maaend_logged_out_reason(), texts.maaend_agreement_reason()
    check("被挤下线的说法：不说「不做无效补跑」，不承诺「重新登录」",
          ("不做无效补跑" in out_reason, "重新登录" in out_reason), (False, False))
    check("协议窗口的说法：照旧不做补跑", "不做补跑" in agree_reason, True)
    print("\n[真数据回放：11-20 09:32-10:13 的任务事件和弹窗读字行，一行一行喂]")
    from ark_relay.core.config import SERVER_TZ
    real = _fix("maaend-2026-11-20/maafw-0932-1013-events-and-dialog.log").read_text(encoding="utf-8").splitlines()

    def ts(s):
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=SERVER_TZ).timestamp()

    r = Rig()
    r.t = ts(real[0][1:24]) - collect_watch.TICK_SECONDS
    r.dog._progress_at = r.dog._pid_seen_at = r.dog._dialog_since = r.t
    w = collect_watch.Watcher(types.SimpleNamespace(maaend_dir="", state_dir=str(tmpdir())), r.notes)
    killed_at = None
    ticks = 0
    for ln in real:
        stamp = ln[1:24]
        line_t = ts(stamp)
        # Between two of these lines MaaFW wrote thousands more and the watcher woke every TICK_SECONDS.
        while r.t + collect_watch.TICK_SECONDS < line_t:
            r.t += collect_watch.TICK_SECONDS
            r.lines += 100
            ticks += 1
            if r.dog.tick(r.lines, stamp[:19], w.agreement_seen, w.logout_seen) and killed_at is None:
                killed_at = datetime.fromtimestamp(r.t, tz=SERVER_TZ).strftime("%H:%M:%S")
        r.t = line_t
        w.feed(ln)
        r.lines += 1
        ticks += 1
        if r.dog.tick(r.lines, stamp[:19], w.agreement_seen, w.logout_seen) and killed_at is None:
            killed_at = stamp[11:19]
    check("回放只走合理步数（不再从 1970 步进到 2026）", ticks < 200, True)
    check("读到几次（每个任务开头一次，09:34-10:07 共 7 个任务）", w.agreement_seen, 7)
    check("09:40:03 第二个任务开头又读到，下一眼（至多 1 分钟内）就结束 MaaEnd，不是 10:57",
          killed_at is not None and "09:40:03" <= killed_at <= "09:41:03", True)


def _part_maaend_watchdog_main():
    """MaaEnd hung -> end MaaEnd.exe so AUTO-MAS retries now, not 45 minutes later."""
    import threading
    import time

    from _fakes import Notes2 as Notes
    from ark_relay.core import texts, winproc
    from ark_relay.core import watch as _watch
    from ark_relay.core.notify import route_of
    from ark_relay.features import collect_watch, errwatch, maaend_watchdog

    drops = _Recs(logging.WARNING)
    _watch.log.addHandler(drops)
    CRASH_LINE, MAAEND_PID, ALL_UP, RUNNING = _CRASH, _PID, _ALL_UP, _WD_RUNNING
    WAITING = _scripts_snap(("MAA", "运行"), ("MaaEnd", "等待"))
    DONE = _scripts_snap(("MaaEnd", "完成"))
    NO_GO = [p for p in ALL_UP if p[0] != "go-service.exe"]
    ALL_KILLED = [MAAEND_PID, 21932, 21940]
    Rig = _Rig
    print("[2026-10-01：MaaEnd 在跑，go-service 崩溃 → 结束 MaaEnd 一次，群里一条报警]")
    r = Rig()
    r.crash(then=0, dump=CRASH_LINE + "\nPC=0x7ffc630b5456\n\ngoroutine 1 gp=0xc000002380 m=0 mp=0x1 "
            "[syscall, 5 minutes]:\n")
    check("崩溃前什么都不做", (r.killed, r.notes.sent), ([], []))
    r.step(60)
    check("结束的是 MaaEnd.exe（和它的两个插件），没碰游戏", r.killed, ALL_KILLED)
    check("只发一条", len(r.notes.sent), 1)
    title, body, alert = r.notes.sent[0]
    for label, got, want in (("标题", title, texts.MAAEND_STUCK_KILLED), ("是真报警", alert, True),
                             ("走群机器人", route_of(title, alert=True), "group"),
                             ("正文有错误码 0xc0000005", "0xc0000005" in body, True),
                             ("正文说已结束", "已结束 MaaEnd" in body, True), ("正文是人话", texts.plain(body), [])):
        check(label, got, want)
    r.run_for(600)
    check("同一个 MaaEnd 不再结束第二次，也不再报第二次", (r.killed, len(r.notes.sent)), (ALL_KILLED, 1))

    _watchdog_agreement(Rig, MAAEND_PID, RUNNING, texts, collect_watch)
    print("\n[maafw.log 10 分钟没有新行 → 结束 + 报警；9 分钟不动作]")
    r = Rig()
    r.run_for(300, new_lines=50, stamp="2026-10-01 15:30:03")
    r.run_for(540)
    check("9 分钟：不动作", (r.killed, r.notes.sent), ([], []))
    r.step(60)
    check("10 分钟：结束 MaaEnd，报警一条", (r.killed[:1], len(r.notes.sent)), ([MAAEND_PID], 1))
    body = r.notes.sent[0][1] if r.notes.sent else ""
    check("正文写 10 分钟和最后一行时间", ("10 分钟" in body, "15:30:03" in body), (True, True))
    check("正文是人话", texts.plain(body), [])
    print("\n[正常：每 65 秒一行新日志 → 不动作]")
    r = Rig()
    r.run_for(65 * 40, every=65, new_lines=1)
    check("43 分钟里一次都没结束", (r.killed, r.notes.sent), ([], []))
    print("\n[MaaEnd 不是「运行」→ 不判、不杀]")
    for label, snap in (("等待", WAITING), ("完成", DONE), ("问不到快照", None)):
        r = Rig(snap=snap)
        r.stderr.write_text(CRASH_LINE + "\n", encoding="utf-8")
        r.run_for(1800)
        check(f"{label}：30 分钟没新行、stderr 有崩溃，也不动作", (r.killed, r.notes.sent), ([], []))
    r = Rig(active=False)
    r.crash(lines=20, then=0)
    r.run_for(1800)
    check("不是 Windows：整个看门狗什么都不做", (r.killed, r.notes.sent), ([], []))
    r = Rig(procs=[p for p in ALL_UP if p[0] != "MaaEnd.exe"])
    r.run_for(1800)
    check("MaaEnd.exe 不在：没东西可结束", r.killed, [])
    print("\n[从等待变成运行：10 分钟从变成运行那一刻算，不从上一行日志算]")
    r = Rig(snap=WAITING)
    r.run_for(1800)
    r.snap = RUNNING
    r.run_for(120, new_lines=5)                        # first sight at +60 s, a new line at +120 s
    r.run_for(540)
    check("最后一行后 9 分钟：不动作", r.killed, [])
    r.step(60)
    check("满 10 分钟：结束", r.killed[:1], [MAAEND_PID])
    print("\n[go-service 不在但日志正常推进 → 绝不盲杀；插件不在且日志停滞达阈值隔 ≥60 秒才动作]")
    r = Rig()
    r.run_for(240, new_lines=20)
    r.procs = NO_GO
    r.run_for(300, new_lines=5)
    check("插件缺席但日志持续推进：绝不误杀", r.killed, [])
    for label, procs, seconds, lines, want in (
            ("日志首次停滞 60 秒且插件不在：开始计失踪，不立即动作", NO_GO, 60, 0, []),
            (None, ALL_UP, 60, 5, None),
            ("中间又见到了，重新数：不动作", NO_GO, 60, 0, []),
            ("隔 30 秒第二次停滞不在：还不动作", NO_GO, 30, 0, []),
            ("隔 ≥60 秒且日志持续停滞：结束（插件已不在，只结束 MaaEnd 和 cpp-algo）", NO_GO, 30, 0, [MAAEND_PID, 21940])):
        r.procs = procs
        r.step(seconds, new_lines=lines)
        if label:
            check(label, r.killed, want)
    body = r.notes.sent[0][1] if r.notes.sent else ""
    check("正文说插件不在了", "go-service.exe 已经不在了" in body, True)
    check("正文是人话", texts.plain(body), [])
    print("\n[MaaEnd 刚起不满 3 分钟：插件还没起来是正常的 → 不动作；满 3 分钟且日志停滞才动作]")
    r = Rig(procs=[p for p in NO_GO if p[0] != "cpp-algo.exe"])
    r.run_for(120, new_lines=0)
    check("2 分钟里不在两次：不动作", r.killed, [])
    r.run_for(180, new_lines=0)
    check("满 3 分钟且日志停滞后再连续两次不在：动作", r.killed[:1], [MAAEND_PID])
    print("\n[MaaEnd 换了新的一次（PID 变了）：旧的计时和旧的崩溃都不算]")
    r = Rig()
    r.run_for(240, new_lines=20)
    r.procs = [("MaaEnd.exe", 30000)]
    r.stderr.write_text(CRASH_LINE + "\n", encoding="utf-8")   # the previous run's dump, still in the file
    r.step(60)
    check("新 PID 第一次见到时 stderr 已有的内容不算", r.killed, [])
    r.stderr.write_text("", encoding="utf-8")                   # go-service relaunched: file rewritten
    r.step(60, new_lines=5)
    r.stderr.write_text(CRASH_LINE + "\n", encoding="utf-8")
    r.step(60, new_lines=5)
    check("重写后的新崩溃照样认得出", r.killed[:1], [30000])
    print("\n[结束失败 → 报警写没结束成]")
    r = Rig(kill_ok=False)
    r.crash(lines=20)
    check("试着结束了一次", r.killed, [MAAEND_PID])
    title, body, alert = r.notes.sent[0] if r.notes.sent else ("", "", False)
    check("标题说没能结束", title, texts.MAAEND_STUCK_KILL_FAILED)
    check("是真报警，走群", (alert, route_of(title, alert=True)), (True, "group"))
    check("正文写结束没成功和原因", ("结束 MaaEnd 没成功" in body, "退出码 128" in body), (True, True))
    check("正文是人话", texts.plain(body), [])
    r.run_for(600)
    check("同一个 PID 不再试、不再报", (len(r.killed), len(r.notes.sent)), (1, 1))
    print("\n[maafw.log 的行数：跟轮转，变短但 bak 里有新行也算有新行]")
    cfg = types.SimpleNamespace(maaend_dir=str(tmpdir()), state_dir=tmpdir())  # start prunes old shots in state_dir
    (Path(cfg.maaend_dir) / "debug").mkdir()
    lp = Path(cfg.maaend_dir) / "debug" / "maafw.log"
    lp.write_text("[2026-10-01 15:29:00.000][INF] a\n" * 50, encoding="utf-8")
    w = collect_watch.Watcher(cfg, Notes())
    w.poll()
    check("读到 50 行，最后一行的时间", (w.lines_seen, w.last_stamp), (50, "2026-10-01 15:29:00"))
    with lp.open("a", encoding="utf-8") as fh:
        fh.write("[2026-10-01 15:30:03.511][INF] b\n")
    lp.rename(lp.parent / "maafw.bak.2026.10.01-15.30.04.000.log")
    lp.write_text("", encoding="utf-8")                # MaaFW started over; the new file is empty
    w.poll()
    check("新文件更短，旧文件尾巴上那一行算新行，时间跟着更新", (w.lines_seen, w.last_stamp), (51, "2026-10-01 15:30:03"))
    w.poll()
    check("没有新内容就不涨", w.lines_seen, 51)
    print("\n[监听线程：日志不动也每隔一段时间叫一次看门狗]")
    ticks = []

    class _FakeDog:
        def __init__(self, *a, **kw):
            pass

        def tick(self, lines, stamp, agreement_seen=0, logout_seen=0):
            ticks.append(lines)

    real_dog, real_tick = maaend_watchdog.Watchdog, collect_watch.TICK_SECONDS
    maaend_watchdog.Watchdog, collect_watch.TICK_SECONDS = _FakeDog, 0.2
    try:
        check("挂上了", collect_watch.start(cfg, Notes()), True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(ticks) < 3:
            time.sleep(0.1)
        check("文件一动不动，看门狗也被叫到了至少 3 次", len(ticks) >= 3, True)
    finally:
        maaend_watchdog.Watchdog, collect_watch.TICK_SECONDS = real_dog, real_tick
    check("线程还活着", any(t.name == "collect-watch" for t in threading.enumerate()), True)
    print("\n[taskkill carries the image name; a plugin-named program outside <maaend>\\agent is left alone]")
    r = Rig()
    r.crash()
    check("names passed with each PID", r.images, ["MaaEnd.exe", "go-service.exe", "cpp-algo.exe"])
    r = Rig(paths={21932: "C:\\other\\go-service.exe", 21940: str(Path(tmpdir()) / "agent" / "cpp-algo.exe")})
    r.crash()
    check("only MaaEnd.exe ended", r.killed, [MAAEND_PID])
    r = Rig()
    r.paths = {21932: str(r.debug.parent / "agent2" / "go-service.exe"), 21940: str(r.debug.parent / "agent" / "cpp-algo.exe")}
    r.crash()
    check("a sibling folder agent2 is not agent", r.killed, [MAAEND_PID, 21940])
    r = Rig(paths={})
    r.crash()
    check("paths unreadable -> plugins not ended", r.killed, [MAAEND_PID])
    print("\n[plugins left running are named in the alarm body (left=)]")
    real_body = texts.maaend_stuck_body
    body_calls = []
    texts.maaend_stuck_body = lambda *a, **kw: body_calls.append((a, kw)) or "正文"
    try:
        r = Rig(paths={21932: "C:\\other\\go-service.exe"})    # cpp-algo's path unreadable
        r.crash()
        check("skipped plugins passed as left", body_calls[-1][1].get("left"),
              ["C:\\other\\go-service.exe", "agent\\cpp-algo.exe"])
        r = Rig()
        r._kill = lambda pid, image: (r.killed.append(pid), (True, "") if image == "MaaEnd.exe" else (False, "退出码 128"))[1]
        r.dog.kill = r._kill
        r.crash()
        check("plugins whose kill failed passed as left", body_calls[-1][1].get("left"),
              ["agent\\go-service.exe", "agent\\cpp-algo.exe"])
        r = Rig()
        r.crash()
        check("all plugins ended -> nothing left", body_calls[-1][1].get("left", []), [])
        # cpp-algo.exe self-exits when MaaEnd.exe dies: already gone before plugin_paths(), it is not "left".
        r = Rig()
        r.paths = {21932: str(r.debug.parent / "agent" / "go-service.exe")}
        orig_kill = r._kill

        def kill_and_exit_cpp(pid, image):
            res = orig_kill(pid, image)
            if image == "MaaEnd.exe":
                r.procs = [x for x in r.procs if x[1] != 21940]
            return res

        r.dog.kill = kill_and_exit_cpp
        r.crash()
        check("plugin exited before plugin_paths -> nothing left", body_calls[-1][1].get("left", []), [])
    finally:
        texts.maaend_stuck_body = real_body
    print("\n[_taskkill: winproc.terminate_pid with expected_name and tree=False; a denied kill is re-checked]")
    real_tpid, real_snap = winproc.terminate_pid, winproc.snapshot
    real_tl, real_sleep = maaend_watchdog._tasklist, maaend_watchdog.time.sleep
    calls = []

    def fake_tpid(res):
        def _run(pid, *, expected_name=None, tree=False, timeout=10.0):
            calls.append((pid, expected_name, tree))
            return res
        return _run

    try:
        maaend_watchdog.time.sleep = lambda _s: None
        with _caught(maaend_watchdog.log, logging.WARNING) as tk:
            winproc.terminate_pid = fake_tpid((False, "拒绝访问（PID 3224）"))
            maaend_watchdog._tasklist = lambda: [("System", 4)]
            check("_taskkill 退出瞬间短暂拒绝访问但复核进程已不在 -> (True, '')",
                  maaend_watchdog._taskkill(3224, "cpp-algo.exe"), (True, ""))
            check("严格 tree=False 不连杀 Endfield.exe", [c[2] for c in calls], [False])
            check("已自行退出时不打 WARNING（不误报中继自己报错）", tk.msgs(), [])
            maaend_watchdog._tasklist = lambda: [("System", 4), ("cpp-algo.exe", 3224)]
            check("_taskkill 拒绝访问且进程仍在 -> (False, 含拒绝访问)", maaend_watchdog._taskkill(3224, "cpp-algo.exe")[0], False)
            check("真没死时仍打 WARNING", len(tk.recs), 1)
            tk.recs.clear()
            winproc.terminate_pid = fake_tpid((True, ""))
            check("_taskkill 目标已退出 -> (True, '')", maaend_watchdog._taskkill(3224, "cpp-algo.exe"), (True, ""))
            check("已自行退出不打 WARNING", tk.msgs(), [])
        check("filters on PID, image and tree=False", calls[-1], (3224, "cpp-algo.exe", False))
        maaend_watchdog._tasklist = real_tl
        winproc.snapshot = lambda: (winproc.ProcState.UNKNOWN, [])
        check("_tasklist 进程表不可读返回 None，不误判进程已不在", maaend_watchdog._tasklist(), None)
        winproc.snapshot = real_snap
        maaend_watchdog._tasklist = lambda: [("MaaEnd.exe", 21260)]
        for label, res in (("name mismatch while live -> not ended",
                            (False, "PID 21260 程序名不匹配（实际 notepad.exe，期望 MaaEnd.exe）")),
                           ("access denied while live -> not ended", (False, "拒绝访问（PID 21260）"))):
            winproc.terminate_pid = fake_tpid(res)
            check(label, maaend_watchdog._taskkill(21260, "MaaEnd.exe"), res)
    finally:
        winproc.terminate_pid, winproc.snapshot = real_tpid, real_snap
        maaend_watchdog._tasklist, maaend_watchdog.time.sleep = real_tl, real_sleep
    print("\n[not one maafw.log line read for this MaaEnd: report once, never kill]")
    with _caught(maaend_watchdog.log, logging.WARNING) as warns:
        r = Rig()
        r.run_for(1200)                              # 20 minutes, no line at all
    check("nothing ended", r.killed, [])
    check("one alarm, the blind one", [t for t, _, _ in r.notes.sent], [texts.MAAEND_WATCH_BLIND])
    check("it is a group alarm", route_of(texts.MAAEND_WATCH_BLIND, alert=True), "group")
    check("the WARNING repeating it is marked as already in the group, not pushed again",
          [bool(getattr(x, errwatch.PUSHED, False)) for x in warns.recs if "读不到 maafw.log" in x.getMessage()], [True])
    r.procs = [p for p in ALL_UP if p[0] != "MaaEnd.exe"]
    r.step(60)
    r.procs = ALL_UP
    r.run_for(1200)
    check("a later MaaEnd with the same PID, unreadable too: rings again",
          [t for t, _, _ in r.notes.sent], [texts.MAAEND_WATCH_BLIND, texts.MAAEND_WATCH_BLIND])
    check("still nothing ended", r.killed, [])
    r = Rig()
    r.run_for(120, new_lines=5)
    r.run_for(660)
    check("lines once, then silence -> the normal stall kill", r.killed, ALL_KILLED)
    check("目录监听在测试期间没掉过", drops.msgs(), [])


def _part_maaend_no_d3d11_alarm():
    """A game started without Direct3D 11 is normal now: no group alarm after a MaaEnd record or at boot."""
    TMP = tmpdir()
    MAAEND = TMP / "maaend"
    (MAAEND / "debug").mkdir(parents=True)
    (TMP / "history").mkdir()
    _relay_env(ARK_HISTORY_DIR=TMP / "history", ARK_MAAEND_DIR=MAAEND, ARK_STATE_DIR=TMP / "state")

    import boot_stages
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.features import efstart as efstart_setup

    handle = _quiet_handle()
    # What errwatch.ErrorKindAlert would take: every WARNING or worse (it sits on the relay's top logger).
    warned = _Recs(logging.WARNING)
    logging.getLogger().addHandler(warned)
    said = lambda: [f"{r.name}: {r.getMessage()}" for r in warned.recs]  # noqa: E731

    player = TMP / "Administrator" / "Player.log"
    player.parent.mkdir()
    player.write_text("\n".join([
        "Mono path[0] = 'D:/endfield/Hypergryph Launcher/games/Endfield Game/Endfield_Data/Managed'",
        "Mono config path = 'D:/endfield/Hypergryph Launcher/games/Endfield Game/MonoBleedingEdge/etc'",
        "[Physics::Module] Initialized MultithreadedJobDispatcher with 15 workers.",
        "Initialize engine version: 2021.3.34f1",
        "[Subsystems] Discovering subsystems at path D:/endfield/x/UnitySubsystems",
        "Forcing GfxDevice: Direct3D 12",
        "Direct3D:",
    ]) + "\n", encoding="utf-8")
    efstart_setup._player_logs = lambda: [str(player)]   # code that still reads Player.log reads this one

    efstart_setup._log_efstart_setup.warning("probe")
    check("the capture sees a WARNING from efstart_setup's logger", said(), ["ark.efstart_setup: probe"])
    warned.recs.clear()
    print("\n[a MaaEnd record lands, Player.log line 6 is not Direct3D 11]")
    start = datetime(2026, 10, 16, 13, 26, 0, tzinfo=SERVER_TZ)
    rec = RunRecord(run_id="2026-10-16/endfield/MaaEnd-09-26-00", script="MaaEnd", user="endfield",
                    started=start, finished=start + timedelta(minutes=30), ok=True, failed_tasks=[],
                    raw={"maaend_result": "Success!"})
    e = _engine(state_dir=tmpdir() / "state", automas=_shifts_automas([_MORNING]), maaend=MAAEND)
    handle._handle(e, rec)
    e._flush_pending()
    check("no WARNING (errwatch would push each one to the group)", said(), [])
    check("nothing to the group", [s for s in e.notifier.sent if s[2]], [])
    print("\n[boot: the Endfield start stage with the same Player.log, written again]")
    warned.recs.clear()
    _t = player.stat().st_mtime + 60
    os.utime(player, (_t, _t))
    boot_stages._endfield_launch = lambda cfg, log, when: None
    boot_stages._stage_endfield_start(Config(), _Notes(), efstart_setup._log_efstart_setup)
    check("no WARNING at boot", said(), [])


def _part_maaend_essence_met():
    """Essence target mode with nothing left to farm is its own ending: not a false green, not work done."""
    from ark_relay.core import ledger as core
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features.collector_maaend import parse_maaend_log
    from ark_relay.features.outcome import maaend_checks, summarize

    REC = _replay("2026-10-16/endfield")
    HIST = (REC / "MaaEnd-09-53-33.log").read_text(encoding="utf-8")
    APP = "\n" + (REC / "2026-10-16-3.log").read_text(encoding="utf-8")
    MET_LINE, GENERIC = "勾选武器的基质均已满足", "基质目标已满足或任务结束"

    def bad(checks) -> dict:
        return {c.label: c.detail for c in checks if not c.ok}

    def ent(raw: dict, incomplete) -> dict:
        return {"run_id": "2026-10-16/endfield/MaaEnd-09-53-33", "script": "MaaEnd", "user": "u", "ok": True,
                "started": datetime(2026, 10, 16, 13, 54, 57, tzinfo=SERVER_TZ).isoformat(),
                "finished": datetime(2026, 10, 16, 14, 11, 39, tzinfo=SERVER_TZ).isoformat(), "incomplete": incomplete,
                "duration_known": True, "transitional": False, "failed_tasks": [],
                "raw": raw, "drops": {}, "recruits": {}, "sanity": None, "sanity_full_at": ""}

    require("fixture has the real ending lines", MET_LINE in HIST and GENERIC in HIST)
    print("[10-16 14:10 那趟：勾选的武器基质已经齐了，没刷]")
    checks = maaend_checks(HIST + APP, [], own_log=True)
    b = bad(checks)
    require("基质刷取 is not judged undone", not any(k.startswith("基质刷取") for k in b), repr(b))
    msg = summarize(checks, "MaaEnd")
    require("no group alert for the whole run", msg is None, repr(msg))
    # With a real failure in the same run the target-met task has its own line and is not listed as done.
    fake = "[2026-10-16 14:12:00.000] 任务开始: ⚔️协议空间\n[2026-10-16 14:12:20.000] 任务完成: ⚔️协议空间\n"
    msg2 = summarize(maaend_checks(HIST + fake + APP, [], own_log=True), "MaaEnd") or ""
    lines2 = msg2.splitlines()
    require("own line 「勾选的武器基质已经齐了、没刷：基质刷取」", texts.OUTCOME_ESSENCE_MET_HEAD + "基质刷取" in lines2, msg2)
    require("not listed under 干成的", not any(ln.startswith("干成的") and "基质刷取" in ln for ln in lines2), msg2)
    print("[只有通用那句「基质目标已满足或任务结束」：照旧报]")
    generic = "\n".join(x for x in HIST.splitlines() if MET_LINE not in x) + "\n"
    require("negative fixture keeps the generic line only", GENERIC in generic and MET_LINE not in generic)
    bg = bad(maaend_checks(generic + APP, [], own_log=True))
    require("still judged undone, with the seconds", "180 秒" in bg.get("基质刷取 真的刷了", ""), repr(bg))
    print("[日报：一行说清没刷、可以换武器]")
    d = tmpdir()
    raw = parse_maaend_log(REC / "MaaEnd-09-53-33.log")
    require("parser: target met recorded", raw.get("maaend_essence_met") is True, repr(raw.get("maaend_essence_met")))
    require("parser: not booked as a farm of 0 runs", "maaend_farm" not in raw, repr(raw.get("maaend_farm")))
    _t, body = core.format_daily("2026-10-16", [ent(raw, msg)])
    require("daily report says it plainly", texts.ESSENCE_TARGET_MET in body, body)
    require("... does not say 刷 基质刷取", "刷 基质刷取" not in body, body)
    require("... the row is not ⚠️ / 没干完", "没干完" not in body and not body.startswith("⚠️"), body)
    (d / "generic.log").write_text(generic, encoding="utf-8")
    graw = parse_maaend_log(d / "generic.log")
    require("parser: generic line alone is not target met",
            "maaend_essence_met" not in graw and graw.get("maaend_farm") == "基质刷取", repr(graw.get("maaend_farm")))
    print("[刷完 1+ 轮后在同一趟目标模式基质均已满足：保留刷取记录并打上 maaend_essence_met]")
    mid_run_log = (
        "[2026-11-26 21:00:00.000] 任务开始: 🪨基质刷取\n"
        "[2026-11-26 21:00:10.000] 当前理智: 240/240\n"
        "[2026-11-26 21:01:20.000] ✅已完成一次基质刷取\n"
        "[2026-11-26 21:01:25.000] 🎯目标模式：勾选武器的基质均已满足，结束任务\n"
        "[2026-11-26 21:01:26.000] 🎉目标模式：基质目标已满足或任务结束\n"
        "[2026-11-26 21:01:27.000] 任务完成: 🪨基质刷取\n"
        "[2026-11-26 21:01:30.000] 自动执行任务完成\n")
    (d / "midrun.log").write_text(mid_run_log, encoding="utf-8")
    mraw = parse_maaend_log(d / "midrun.log")
    require("mid-run met: sets both maaend_essence_met and farm runs",
            mraw.get("maaend_essence_met") is True and mraw.get("maaend_farm") == "基质刷取"
            and mraw.get("maaend_farm_runs") == 1, repr(mraw))
    m_checks = maaend_checks(mid_run_log, [], own_log=True)
    require("mid-run met: outcome green", bad(m_checks) == {}, repr(bad(m_checks)))
    _mt, mbody = core.format_daily("2026-11-26", [ent(mraw, "")])
    require("mid-run met daily note does not claim 0 runs",
            texts.ESSENCE_TARGET_MET_AFTER_FARM in mbody and texts.ESSENCE_TARGET_MET not in mbody, mbody)
    for t in (texts.ESSENCE_TARGET_MET, texts.ESSENCE_TARGET_MET_AFTER_FARM, texts.OUTCOME_ESSENCE_MET_HEAD,
              texts.ESSENCE_FILLER_SWITCHED, texts.essence_filler_friend_body(["玉中身", "唤月"]),
              texts.essence_filler_friend_body([])):
        require(f"plain language: {t}", texts.plain(t) == [], repr(texts.plain(t)))


def _part_maaend_essence_stamina_out():
    """MaaEnd v2.34's 「体力不足，任务结束」 is the out-of-sanity ending of 基质刷取."""
    from ark_relay.features import outcome
    from ark_relay.features.collector_maaend import parse_maaend_log

    LOG_PATH = _fix("maaend-2026-10-19/MaaEnd-07-14-29.log")
    LOG = LOG_PATH.read_text(encoding="utf-8")
    STOP = "😴**体力不足，任务结束**"
    bad = lambda text: {c.label: c.detail for c in outcome.maaend_checks(text, []) if not c.ok}  # noqa: E731

    require("the real record holds the stop line", STOP in LOG)
    require("「体力不足，任务结束」 counts as 基质刷取's ending, no 「真的刷了」 failure", "基质刷取 真的刷了" not in bad(LOG))
    stripped = "\n".join(ln for ln in LOG.splitlines() if "体力不足" not in ln and "如需继续刷取" not in ln)
    require("without the stop line a 76 s 基质刷取 still alerts", "76 秒" in bad(stripped).get("基质刷取 真的刷了", ""))
    require("the sanity collector reads the new stop line as sanity exhausted",
            parse_maaend_log(LOG_PATH).get("sanity_exhausted") is True)
    proto = dict((name, rx) for name, rx, _ in outcome._MAAEND_WORK)["协议空间"]
    require("协议空间 counts 「体力不足，任务结束」 as its ending", bool(proto.search(STOP)))
    require("协议空间 still counts the old 理智不足", bool(proto.search("理智不足")))


def _part_maaend_full_at_anchor():
    """Endfield's full-again time counts from the reading, and a floor 0 gets none."""
    from ark_relay.core import collector
    from ark_relay.core.config import SERVER_TZ

    fin = datetime(2026, 10, 12, 10, 58, 40, tzinfo=SERVER_TZ)
    raw: dict = {}
    collector._enrich_record(raw, "MaaEnd", _fix("maaend-sanity-1013/2026-10-12_MaaEnd-06-04-00.log"), True, [], fin)
    check("full at from the reading's time", raw.get("sanity_full_at"), "理智将在 2026-10-13 19:45 回满。")
    raw = {"sanity": 0, "sanity_exhausted": True, "sanity_cap": 360}
    collector._enrich_record(raw, "MaaEnd", Path("/nonexistent/MaaEnd.log"), True, [], fin)
    check("exhausted and 0: no sentence", raw.get("sanity_full_at") or "", "")
    src = _fix("maaend-sanity-1013/2026-10-13_MaaEnd-05-36-57.log").read_text(encoding="utf-8")
    fin = datetime(2026, 10, 13, 9, 54, tzinfo=SERVER_TZ)
    for first, want_left, want in ((160, 0, "理智将在 2026-10-15 05:05 回满。"), (60, 0, "")):
        p = tmpdir() / "MaaEnd.log"
        p.write_text(src.replace("当前理智 198/360", f"当前理智 {first}/360"), encoding="utf-8")
        raw = {}
        collector._enrich_record(raw, "MaaEnd", p, True, [], fin)
        check(f"read {first}, exhausted: left", raw.get("sanity"), want_left)
        check(f"read {first}, exhausted: full-at", raw.get("sanity_full_at") or "", want)


def _part_maaend_round_upper_bound():
    """A MaaEnd round is judged on its own error pictures and app-log lines only, not the later rounds'."""
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import handle

    def at(h, m, s=0):
        return datetime(2026, 10, 1, h, m, s, tzinfo=SERVER_TZ)

    def put(p: Path, when: datetime, text: str | None = None):
        p.write_text(text, encoding="utf-8") if text is not None else p.write_bytes(b"png")
        os.utime(p, (when.timestamp(), when.timestamp()))

    START1, END1 = at(15, 24, 12), at(15, 29, 59)
    UNTIL1 = END1 + timedelta(minutes=5)
    LATER_SHOT = "2026.10.01-16.44.46.960___MapNavigatorObstacleDevice_InteractPost.png"
    own = "2026.10.01-15.27.03.000___Own.png"
    root = tmpdir()
    oe = root / "debug" / "on_error"
    oe.mkdir(parents=True)
    put(oe / LATER_SHOT, at(16, 44, 46))
    put(oe / own, at(15, 27, 3))
    put(root / "debug" / "2026-10-01-3.log", at(16, 58, 20), "\n".join([
        "2026-10-01 15:24:20 INFO  [App] 开始任务: 🛍️信用点购物",
        "2026-10-01 15:29:50 INFO  [App] 任务完成: 🛍️信用点购物",
        "2026-10-01 16:12:20 INFO  [App] 开始任务: 🛍️信用点购物",
        "  continuation of the 16:12 line",
        "2026-10-01 16:58:20 INFO  [App] 任务失败: 🛍️信用点购物",
    ]) + "\n")
    print("[pictures: only the round's own, up to finish + 5 min]")
    check("the first round's pictures", handle._maaend_new_shots(root, START1, UNTIL1), [own])
    check("no bound -> as before", handle._maaend_new_shots(root, START1), sorted([LATER_SHOT, own]))
    print("\n[app log: lines cut by their own stamps]")
    text = handle._maaend_app_log(root, START1, UNTIL1)
    check("keeps the round's lines", "15:29:50" in text, True)
    check("drops the later round's lines", ("16:12:20" in text, "continuation" in text, "16:58:20" in text),
          (False, False, False))
    check("a file with no stamps is kept whole", handle._in_window("no stamp here\nnor here", START1, UNTIL1),
          "no stamp here\nnor here")
    print("\n[the outcome check, real functions: judged without the later round's picture and lines]")
    hist = root / "MaaEnd-11-23-07.log"
    hist.write_text("[2026-10-01 15:24:20.000] 任务开始: 🛍️信用点购物\n"
                    "[2026-10-01 15:29:40.000] 任务完成: 🛍️信用点购物\n", encoding="utf-8")
    rec = RunRecord(run_id="2026-10-01/endfield/MaaEnd-11-23-07", script="MaaEnd", user="endfield",
                    started=START1, finished=END1, ok=True, log_path=hist)
    msg = handle._verify_outcome(types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=root, state_dir=root)),
                                 rec) or ""
    check("the later picture is not named", LATER_SHOT in msg, False)
    check("its own picture is (the round, like 10-01's, has no 「自动执行任务完成」)", own in msg, True)


def _part_maaend_sanity():
    """MaaEnd 的「剩余理智」报的是扣费之前的数字；回满时刻、超上限、采集路线的读法。"""
    TMP = tmpdir()
    os.environ.update(ARK_STATE_DIR=str(TMP), ARK_HISTORY_DIR=str(TMP))
    from ark_relay.core import collector, ledger
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import collector_maaend

    def parse(text):
        p = TMP / "x.log"
        p.write_text(text, encoding="utf-8")
        return collector.parse_maaend_log(p)

    def lines(day, rows):
        return "".join(f"[2026-08-{day} {t}] {m}\n" for t, m in rows)
    print("[最后一次扣成了 —— 要减掉一次消耗]")
    got = parse(lines(24, (("09:36:31.345", "当前理智 201/360"), ("09:36:32.000", "进入协议空间成功"),
                           ("09:37:24.957", "当前理智 201/360"), ("09:37:25.648", "尝试使用理智消耗许可"),
                           ("09:37:26.000", "确认领取奖励"), ("09:37:31.284", "理智不足，结束任务"))))
    check("看不到下降时用兜底的单次消耗", got.get("sanity"), 201 - collector_maaend._END_PS_COST)
    check("上限照报", got.get("sanity_cap"), 360)
    print("\n[最后一次被拒了 —— 读数就是终值]")
    got = parse(lines(25, (("09:38:08.067", "当前理智 241/360"), ("09:38:25.358", "进入协议空间成功"),
                           ("09:39:21.584", "当前理智 241/360"), ("09:39:22.286", "尝试使用理智消耗许可"),
                           ("09:39:31.507", "进入协议空间成功"), ("09:40:21.032", "当前理智 81/360"),
                           ("09:40:21.767", "尝试使用理智消耗许可"), ("09:40:22.006", "理智不足，尝试不使用理智消耗许可"),
                           ("09:40:28.560", "理智不足，结束任务"))))
    check("最后一次没扣就不减", got.get("sanity"), 81)
    check("协议空间次数", got.get("protocol_runs"), 2)
    check("知道是理智不足才收工", got.get("sanity_exhausted"), True)
    print("\n[日志里有真实下降时，用实测值而不是兜底常量（单次消耗 40）]")
    got = parse(lines(25, (("10:00:00.000", "当前理智 120/360"), ("10:00:01.000", "尝试使用理智消耗许可"),
                           ("10:01:00.000", "当前理智 80/360"), ("10:01:01.000", "尝试使用理智消耗许可"),
                           ("10:01:02.000", "确认领取奖励"))))
    check("按实测的 40 减，而不是兜底的 160", got.get("sanity"), 40)
    check("没有理智行就不写这个字段", "sanity" in parse("[2026-08-25 09:00:00.000] 任务完成: 🎁基建任务\n"), False)
    print("\n[回满时间：MAA 自己写在 JSON 里，另外两个得算]")
    ref = datetime(2026, 8, 25, 9, 42, tzinfo=SERVER_TZ)
    ref2 = datetime(2026, 8, 25, 13, 19, tzinfo=SERVER_TZ)
    for label, args, want in (
            ("终末地 81/360 的回满时刻（7 分 12 秒 1 点）", (81, 360, collector._END_SANITY_SEC_PER_POINT, ref),
             "理智将在 2026-08-26 19:10 回满。"),
            ("鸣潮 42/240 的回满时刻（6 分钟 1 点）", (42, 240, collector._OKWW_SEC_PER_POINT, ref2),
             "理智将在 2026-08-26 09:07 回满。"),
            ("已经满了就不说回满", (240, 240, 360, ref2), ""),
            ("超上限也不说", (400, 360, 432, ref), "")):
        check(label, collector._full_at_sentence(*args), want)
    # The rates themselves: wrong ones would give a wrong time in every report.
    check("终末地 7 分 12 秒", collector._END_SANITY_SEC_PER_POINT, 432)
    check("鸣潮 6 分钟", collector._OKWW_SEC_PER_POINT, 360)
    print("\n[超上限读数照实记、日报标溢出、不给回满时刻（2026-09-03 那趟真实读数 979→659，每次整 80 地减）]")
    got = parse("".join(f"[2026-09-03 {t}] 当前理智 {v}/360\n[2026-09-03 {t[:-4]}.999] 尝试使用理智消耗许可\n"
                        for t, v in (("11:52:57.875", 979), ("11:55:09.730", 899), ("11:57:10.293", 819),
                                     ("11:59:36.505", 739), ("12:01:29.861", 659))))
    check("超上限读数不被压回上限：659 再减最后一次的 80", (got.get("sanity"), got.get("sanity_cap")), (579, 360))
    left = ledger._block_maaend({"sanity": 579, "sanity_full_at": ""}, {"sanity_cap": 360},
                                datetime(2026, 9, 3, 12, 5, tzinfo=SERVER_TZ))[3]
    check("日报剩余写明超上限在溢出，不编回满时刻", left, ["理智 579/360（已超上限，理智在溢出）"])
    print("\n[自动采集：没走通的路线要点名（2026-09-11 真实日志）；非采集日的 0 分钟不算「做了」（09-05 周六）]")
    got = collector.parse_maaend_log(_fix("collect-retry-2026-09-11/automas-MaaEnd-06-17-17.log"))
    check("走通 15/17（线路1-3 和 路线4-17 两种写法都算）",
          (got.get("maaend_collect_done"), got.get("maaend_collect_total")), (15, 17))
    check("没走通的名字", got.get("maaend_collect_failed"), ["路线15：红矛叶", "路线16：协议纹石"])
    check("没走通的路线号（给收窄用）", got.get("maaend_collect_failed_ids"), ["Route15", "Route16"])
    got = collector.parse_maaend_log(_replay("2026-09-05/endfield/MaaEnd-05-27-42.log"))
    check("记下是哪天被排班跳过的", got.get("maaend_collect_skipped"), "周六")
    check("跳过的那天没有路线计数", "maaend_collect_total" in got, False)
    notes = ledger._block_maaend({"ok": True, "raw": got, "started": "2026-09-05T09:00:00+08:00"}, got,
                                 datetime(2026, 9, 5, 9, 55, tzinfo=SERVER_TZ))[4]
    check("备注说的是按排班跳过", any("周六不是采集日" in n and "按排班跳过" in n for n in notes), True)
    check("「做了」里不再出现自动采集", any("自动采集" in n and "做了" in n for n in notes), False)


def _part_maaend_sanity_fit():
    """Endfield sanity is a figure only when the log's readings fit the per-claim rule (40 per 「补充理智」)."""
    from ark_relay.core import ledger as ledger_rows
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features.collector_maaend import parse_maaend_log

    LOG = _fix("maaend-sanity-1013/2026-10-08_MaaEnd-05-29-15.log")
    fin = datetime(2026, 10, 8, 9, 57, tzinfo=SERVER_TZ)

    def cost_row(o):
        return ledger_rows._block_maaend({"ok": True, "raw": o, "sanity": o.get("sanity")}, o, fin)[1]

    real = parse_maaend_log(LOG)
    require("real log fits: 720 spent", real.get("maaend_sanity_spent") == 720 and not real.get("maaend_sanity_unfit"),
            f"got {real.get('maaend_sanity_spent')!r}, unfit {real.get('maaend_sanity_unfit')!r}")
    require("real log cost row", cost_row(real) == ["理智 720，加强剂 14"], f"got {cost_row(real)!r}")
    lines = LOG.read_text(encoding="utf-8").splitlines(keepends=True)
    first = next(i for i, x in enumerate(lines) if "补充理智" in x)
    bad = tmpdir() / LOG.name
    bad.write_text("".join(lines[:first] + lines[first + 1:]), encoding="utf-8")
    o = parse_maaend_log(bad)
    require("misfit: no spent figure", o.get("maaend_sanity_spent") is None, f"got {o.get('maaend_sanity_spent')!r}")
    require("misfit: not filled in later", o.get("maaend_sanity_runs_only") is None, f"got {o.get('maaend_sanity_runs_only')!r}")
    require("misfit: cost row omits unread sanity, keeps confirmed medicine", cost_row(o) == ["加强剂 13"],
            f"got {cost_row(o)!r}")


def _part_maaend_sanity_one_formula():
    """Endfield sanity spent and left come from one rule, checked on real logs."""
    from ark_relay.core import ledger as ledger_rows
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features.collector_maaend import parse_maaend_log

    D = _fix("maaend-sanity-1013")
    for name, runs, spent, left, potions in (("2026-10-13_MaaEnd-05-36-57.log", 1, 160, 38, None),
                                             ("2026-10-07_MaaEnd-05-29-05.log", 2, 240, 37, None),
                                             ("2026-10-08_MaaEnd-05-29-15.log", 5, 720, 78, 14),
                                             ("2026-10-08_MaaEnd-06-34-21.log", 1, 80, 5, None)):
        o = parse_maaend_log(D / name)
        for what, key, want in (("runs", "maaend_farm_runs", runs), ("spent", "maaend_sanity_spent", spent),
                                ("left", "sanity", left), ("potions", "maaend_medicine", potions)):
            check(f"{name} {what}", o.get(key), want)
    # The report row: a run that claimed is never 「一次没开成」, even with no figure.
    fin = datetime(2026, 10, 13, 9, 54, tzinfo=SERVER_TZ)
    o = parse_maaend_log(D / "2026-10-13_MaaEnd-05-36-57.log")
    for label, raw, ent, want in (
            ("ran, no figure: neither 一次没开成 nor 没读到 (omitted from daily report)",
             {"maaend_farm": "协议空间", "maaend_farm_runs": 1, "sanity_exhausted": True,
              "maaend_farm_drops": {"折金票": 68000}}, {}, []),
            ("no run, exhausted: 一次没开成", {"maaend_farm": "协议空间", "sanity_exhausted": True}, {}, ["理智不足，一次没开成"]),
            ("10-13 cost row", o, {"sanity": o["sanity"]}, ["理智 160，加强剂 0"])):
        check(label, ledger_rows._block_maaend({"ok": True, "raw": raw, **ent}, raw, fin)[1], want)


def _part_maaend_update_after_done():
    """MaaEnd restarting itself into a new build after its shift's round was done: no make-up, no push."""
    from _fakes import Lines

    TMP = tmpdir()
    MAAEND = TMP / "maaend"
    (MAAEND / "debug").mkdir(parents=True)
    (TMP / "history").mkdir()
    _relay_env(ARK_HISTORY_DIR=TMP / "history", ARK_MAAEND_DIR=MAAEND, ARK_STATE_DIR=TMP / "state")
    from ark_relay.core import ledger as core
    from ark_relay.core import statestore as techlog
    from ark_relay.core.config import RunRecord

    handle = unresolved = _quiet_handle()
    MACHINE = _shifts_automas([_MORNING, ("晚班", ["21:30"], ["MAA"])])            # 晚班 is MAA only
    BOTH = _shifts_automas([_MORNING, ("晚班", ["21:30"], ["MAA", "MaaEnd"])])     # for the other-shift case
    LINES = Lines()
    handle.log.addHandler(LINES)
    handle.log.setLevel(logging.DEBUG)
    for at, version in ((_t(4, 9, 50, 53), "v2.32.0-beta.1"), (_t(4, 21, 50, 53), "v2.32.0-beta.9"),
                        (_t(5, 11, 30, 14), "v2.32.0-beta.2"), (_t(12, 10, 58, 11), "v2.33.0-beta.2")):
        _mxu_install(MAAEND, at, version)
    S4, R4 = _success(4, "05-26-41", _t(4, 9, 26, 41), 23), _restart(4, "05-50-53", _t(4, 9, 50, 53))
    S5, R5 = _success(5, "06-39-48", _t(5, 10, 39, 48), 49), _restart(5, "07-30-14", _t(5, 11, 30, 14))
    R12, S12 = _restart(12, "06-58-11", _t(12, 10, 58, 11)), _success(12, "06-58-38", _t(12, 10, 58, 38), 30)
    DROPPED = "前面那趟已经做完"
    UNDONE = "MaaEnd 这一轮有 1 项没干成：\n· 据点交易：没做"

    def build(automas=MACHINE, undone=None):
        return _engine(state_dir=tmpdir() / "state", automas=automas, maaend=MAAEND, undone=undone)

    def run(e, recs, flush=True):
        LINES.lines.clear()
        for r in recs:
            handle._handle(e, r)
        if flush:
            e._flush_pending()
        return [(ti, b) for ti, b, a in e.notifier.sent if a]

    def said(fragment):
        return any(fragment in ln for ln in LINES.lines)

    def kinds(e, day):
        return core.episode_kinds(e.state.read_ledger(day))

    def reds(e, fragment):
        """Red items in e's technical log whose text names `fragment`."""
        return [x for f in sorted(techlog.tech_dir(e.cfg.state_dir).glob("*.md"))
                for _, x in techlog.unhandled(f.read_text(encoding="utf-8")) if fragment in x]

    first = None
    for recs, R, S, ver, day, never in (
            ([S4, R4], R4, S4, "v2.32.0-beta.1", "2026-10-04", ("先压着看后面的重试", "最终失败", "只进日报")),
            ([R4, S4], R4, S4, None, "2026-10-04", ("重试后成功",)),        # nothing was retried
            ([S5, R5], R5, S5, "v2.32.0-beta.2", "2026-10-05", ())):
        print(f"\n[{day} as it landed: {' then '.join(r.run_id for r in recs)}]")
        e = build()
        first = first or e
        got = run(e, recs)
        check("nothing to the group, no notice of any kind (not Server酱 either)", (got, e.notifier.sent), ([], []))
        check("not held, no _recovered bypass", (dict(e._pending), hasattr(e, "_recovered")), ({}, False))
        check("the log says the earlier round was done (and the update it was)",
              said(f"{R.run_id} {DROPPED}（{S.run_id}）" + (f"，这趟是装新版 {ver} 重启" if ver else "")))
        check(f"none of {never} in the log", [f for f in never if said(f)], [])
        check("the daily report books the restart as the update", kinds(e, day).get(R.run_id), "update")

    e = first
    ledger = {x["run_id"]: x for x in e.state.read_ledger("2026-10-04")}
    check("the restart stays in the ledger, named as the update",
          (ledger.get(R4.run_id, {}).get("raw") or {}).get("maaend_update_restart"), "v2.32.0-beta.1")
    check("the success stays in the ledger", ledger.get(S4.run_id, {}).get("ok"), True)
    tech: list = []
    title, body = core.format_daily("2026-10-04", e.state.read_ledger("2026-10-04"), tech=tech)
    check("the daily title counts no MaaEnd failure", "终末地失败" in title, False)
    check("update restart transition is omitted from daily report (no 不算失败)",
          "不算失败" not in body and "终末地装了新版" not in body)
    check("the version is in the technical log line, not the report",
          ("v2.32.0-beta.1" in body, any("MaaEnd 装新版 v2.32.0-beta.1" in t for t in tech)), (False, True))
    e._flush_pending()
    check("a later tick says nothing", e.notifier.sent, [])
    handle._handle(e, R4)      # the same record replayed (handling broke off midway)
    check("a replay of the same record says nothing either", e.notifier.sent, [])
    print("\n[the success was in another shift: the restart is held and rings as before]")
    late = _restart(4, "17-50-53", _t(4, 21, 50, 53))
    e = build(BOTH)
    check("the two are in different shifts", (unresolved.where(e, S4)[1], unresolved.where(e, late)[1]), ("早班", "晚班"))
    got = run(e, [S4, late])
    check("not dropped", said(DROPPED), False)
    check("held, then one alarm for 晚班", (len(got), bool(got) and "晚班" in got[0][0]), (1, True))
    e = build(BOTH)
    run(e, [late, S4])
    check("reverse order: not dropped either", said(DROPPED), False)
    check("the daily report does not hide it", kinds(e, "2026-10-04").get(late.run_id), None)
    print("\n[a success that left work undone does not count]")
    e = build(undone=UNDONE)
    run(e, [S4, R4], flush=False)
    check("not dropped, held as before", (said(DROPPED), list(e._pending)), (False, [("MaaEnd", "endfield")]))
    e = build(undone=UNDONE)
    run(e, [R4, S4], flush=False)
    check("reverse order: not dropped either", said(DROPPED), False)
    check("reverse order: the held restart settled via update transition (no _pending left)", list(e._pending), [])
    check("reverse order: not marked as the update on the ledger",
          ({x["run_id"]: x for x in e.state.read_ledger("2026-10-04")}[R4.run_id].get("raw") or {})
          .get("maaend_update_after_done"), None)
    print("\n[a success stopped by the red button does not count]")
    e = build()
    e.state.append_ledger(S4)
    e.state.mark_raw("2026-10-04", S4.run_id, "manual_stop", "10-04 09:49 停一切")
    check("no done round", unresolved.done_in_shift(e, R4), "")
    e.state.mark_raw("2026-10-04", S4.run_id, "manual_stop", "")
    check("without the stop it is the done round", unresolved.done_in_shift(e, R4), S4.run_id)
    print("\n[without any success the restart is held as before (10-01's path)]")
    e = build()
    run(e, [R4], flush=False)
    check("held, 「先压着」 as before", (list(e._pending), said("先压着看后面的重试")), ([("MaaEnd", "endfield")], True))
    print("\n[10-12: the success started after the restart is not the shift's done round; either order is the update]")
    e = build()
    e.state.append_ledger(S12)
    check("a round started after the restart is not the shift's done round", unresolved.done_in_shift(e, R12), "")
    for recs in ([S12, R12], [R12, S12]):
        e = build()
        got = run(e, recs)
        tag = " then ".join(r.run_id[-8:] for r in recs)
        check(f"[{tag}] not let go as 「前面那趟已经做完」, nothing to the group, nothing held",
              (said(DROPPED), got, dict(e._pending)), (False, [], {}))
        check(f"[{tag}] normal update restart settled at INFO (no false red item)", reds(e, R12.run_id), [])
        check(f"[{tag}] the daily report books it as the update", kinds(e, "2026-10-12").get(R12.run_id), "update")
    print("\n[10-12: a held failure is not replaced by the update restart that follows it]")
    F12 = RunRecord(run_id="2026-10-12/endfield/MaaEnd-06-04-00", script="MaaEnd", user="endfield",
                    started=_t(12, 10, 4, 0), finished=_t(12, 10, 40, 0), ok=False, failed_tasks=["协议空间"],
                    raw={"maaend_result": "MaaEnd 部分任务执行失败: 协议空间"})
    e = build()
    run(e, [F12, R12], flush=False)
    check("the held record is still the failure", [r.run_id for r in e._pending.values()], [F12.run_id])
    handle._handle(e, S12)
    e._flush_pending()
    check("real failure healed by retry pushes ⚠️ straight to group",
          [x[0] for x in e.notifier.sent if x[2]], ["⚠️ MaaEnd 中途失败过，重试后成功"])
    check("the red item names the failure and its task", [("协议空间" in x) for x in reds(e, F12.run_id)], [True])


def _part_maaend_update_record():
    """AUTO-MAS's own MaaEnd update record is not a run; stage prefixes are not failures."""
    import sqlite3

    TMP = tmpdir()
    AUTOMAS = TMP / "AUTO-MAS"
    write_mas_yaml(AUTOMAS, queues=[], scripts=[])
    HISTORY = TMP / "history"
    MAAEND = TMP / "maaend"
    (MAAEND / "debug").mkdir(parents=True)
    _relay_env(ARK_HISTORY_DIR=HISTORY, ARK_AUTOMAS_DIR=AUTOMAS, ARK_MAAEND_DIR=MAAEND, ARK_STATE_DIR=TMP / "state")
    from ark_relay.core import collector
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch

    handle = records = _quiet_handle()
    grab = _Recs()
    logging.getLogger(errwatch.ARK).addHandler(grab)
    logging.getLogger(errwatch.ARK).setLevel(logging.DEBUG)
    seq = [0]

    def write(stem, result, log_lines, mtime, day="2026-10-12"):
        """One AUTO-MAS history.db row with its log file."""
        seq[0] += 1
        rid = f"rid-{seq[0]}-{stem}"
        log_rel = f"{day}/{rid}/0.log"
        log_file = HISTORY / log_rel
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("".join(x + "\n" for x in log_lines), encoding="utf-8")
        t = datetime(int(day[:4]), int(day[5:7]), int(day[8:10]), *mtime, tzinfo=SERVER_TZ).timestamp()
        os.utime(log_file, (t, t))
        db = TMP / "data" / "history.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE IF NOT EXISTS records (id TEXT, time TEXT, date TEXT, username TEXT, "
                    "script_name TEXT, message TEXT, data TEXT, log_path TEXT, timestamp REAL)")
        con.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (rid, f"{day}T{stem.split('-', 1)[1].replace('-', ':')}", day, "endfield", "MaaEnd", result,
                     "{}", log_rel, float(seq[0])))
        con.commit()
        con.close()

    def attempt(day_h, tasks):
        """A MaaEnd round's log: connect, then each (start, end, emoji+task, result) line pair."""
        out = [f"[2026-10-12 {day_h}] 窗口连接成功: Endfield"]
        for start, end, name, how in tasks:
            out += [f"[2026-10-12 {start}] 任务开始: {name}", f"[2026-10-12 {end}] 任务{how}: {name}"]
        return out

    CLOSE = "❌关闭游戏（PC）"
    write("MaaEnd-06-04-00", "MaaEnd 部分任务执行失败: ⚔️协议空间", attempt("10:04:05.000", (
        ("10:05:19.000", "10:07:43.000", "🎁赠送干员礼物", "完成"), ("10:07:43.100", "10:08:02.000", "🔧装备制造", "完成"),
        ("10:08:02.100", "10:57:50.000", "⚔️协议空间", "失败"), ("10:57:50.100", "10:57:53.000", CLOSE, "完成"))),
        (11, 38, 13))
    # AUTO-MAS's update step: its four status lines (AUTO-MAS app.log 605-608), no timestamps.
    write("MaaEnd-06-58-11", "[更新] Success!", ["首阶段检测到 MaaEnd 更新，正在确认安装结果", "正在准备 MaaEnd 更新会话",
                                               "MaaEnd 正在检查并安装更新", "MaaEnd 已更新到 v2.33.0-beta.2"], (11, 38, 13))
    write("MaaEnd-06-58-38", "Success!", attempt("10:58:40.000", (
        ("10:59:55.000", "11:01:43.000", "🎁赠送干员礼物", "完成"), ("11:01:43.100", "11:01:59.000", "🔧装备制造", "完成"),
        ("11:01:59.100", "11:30:00.000", "⚔️协议空间", "完成"), ("11:38:05.000", "11:38:08.000", CLOSE, "完成"))),
        (11, 38, 13))
    # MXU's own log: the install AUTO-MAS triggered right after the update step began.
    (MAAEND / "debug" / "2026-10-12-4.log").write_text("\n".join([
        "2026-10-12 10:58:12 INFO  [App] 检测到待安装更新: v2.33.0-beta.2",
        "2026-10-12 10:58:13 INFO  [App] 开始安装更新: D:/ark/maaend/cache\\11021.zip -> D:\\ark\\maaend",
        "2026-10-12 10:58:14 INFO  [App] 更新安装完成",
    ]) + "\n", encoding="utf-8")

    def collector_lines(level):
        return [r.getMessage() for r in grab.recs if r.name == "ark.collector" and r.levelno == level]

    def update_infos(fragment="[更新] Success!"):
        return [m for m in collector_lines(logging.INFO) if fragment in m]
    print("[10-12 replay: the collector sees two runs, not three]")
    got = collector.scan(HISTORY, set(), MAAEND)
    check("run ids", [r.run_id.rsplit("/", 1)[1] for r in got], ["MaaEnd-06-04-00", "MaaEnd-06-58-38"])
    check("verdicts", [(r.ok, r.failed_tasks) for r in got], [(False, ["协议空间"]), (True, [])])
    check("the update is one technical-log line, carrying AUTO-MAS's words", len(update_infos()), 1)
    check("no collector warning (group) for it", collector_lines(logging.WARNING), [])
    collector.scan(HISTORY, {r.run_id for r in got}, MAAEND)
    check("the next scan does not log it again", len(update_infos()), 1)
    print("\n[10-12 replay through the handler: recovered on retry, no update label]")
    grab.recs.clear()
    e = _engine()
    for r in got:
        handle._handle(e, r)
    e._flush_pending()
    ledger = e.state.read_ledger("2026-10-12")
    msgs = [r.getMessage() for r in grab.recs]
    check("ledger rows", [x["run_id"].rsplit("/", 1)[1] for x in ledger], ["MaaEnd-06-04-00", "MaaEnd-06-58-38"])
    check("no 「重试被用掉」 anywhere in the ledger",
          any("重试被用掉" in t for x in ledger for t in x.get("failed_tasks") or []), False)
    check("no update-restart mark", [(x.get("raw") or {}).get("maaend_update_restart") for x in ledger], [None, None])
    check("attempts", records._attempts(e, got[-1], "2026-10-12"), 2)
    healed = [m for m in msgs if "重试后通过" in m]
    check("one recovery line saying a retry healed it, ran 2 times",
          (len(healed), bool(healed) and healed[0].startswith("⚠️ MaaEnd 中途失败过，重试后成功") and "跑了 2 次" in healed[0]),
          (1, True))
    check("nothing says 重试被用掉", [m for m in msgs if "重试被用掉" in m], [])
    # (Machine-check pushes about task-end pictures fire because the fixture has none; not about this record.)
    check("no push mentions the update", [t for t, b, a in e.notifier.sent if "更新" in t + b], [])

    def judge(stem, result, log_lines=("[2026-10-13 12:00:00.000] 窗口连接成功: Endfield",)):
        d = HISTORY / "2026-10-13" / "endfield"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{stem}.json").write_text(json.dumps({"maaend_result": result}, ensure_ascii=False), encoding="utf-8")
        (d / f"{stem}.log").write_text("".join(x + "\n" for x in log_lines), encoding="utf-8")
        return collector.parse_record(d / f"{stem}.json", HISTORY, MAAEND)
    print("\n[stage prefixes are stripped before judging]")
    for label, stem, result, get, want in (
            ("[日常] Success! is a success", "MaaEnd-01-00-00", "[日常] Success!", lambda r: (r.ok, r.failed_tasks), (True, [])),
            ("[自动采集] failure names its task", "MaaEnd-01-00-01", "[自动采集] MaaEnd 部分任务执行失败: 🧺自动采集",
             lambda r: (r.ok, r.failed_tasks), (False, ["自动采集"])),
            ("[送货] stub stays transitional", "MaaEnd-01-00-02", "[送货] 未捕获到日志", lambda r: (r.ok, r.transitional),
             (False, True))):
        check(label, get(judge(stem, result)), want)
    print("\n[update records]")
    grab.recs.clear()
    check("[更新] 跳过更新 is not a run", judge("MaaEnd-01-00-03", "[更新] 跳过更新"), None)
    check("…technical log only", (update_infos("MaaEnd-01-00-03") != [], collector_lines(logging.WARNING)), (True, []))
    upd_fail = "MaaEnd 更新失败，已停止后续任务: MXU 日志报告安装失败，已停止后续任务"
    r = judge("MaaEnd-06-58-11", f"[更新] {upd_fail}", [upd_fail])
    check("a failed update is a real failure", (r.ok, r.failed_tasks), (False, [upd_fail]))
    r.started = datetime(2026, 10, 12, 10, 58, 11, tzinfo=SERVER_TZ)   # inside the MXU install window
    records._mark_update_restart(_engine(), r)
    check("…the restart rule leaves it alone", (r.transitional, r.raw.get("maaend_update_restart")), (False, None))
    r = judge("MaaEnd-01-00-05", "[更新] MaaEnd 更新被中止")
    check("an aborted update is a real failure", (r.ok, r.failed_tasks), (False, ["MaaEnd 更新被中止"]))
    print("\n[a failed update through the handler: booked as a failure, not as an update restart]")
    write("MaaEnd-06-58-11", f"[更新] {upd_fail}", [upd_fail], (11, 0, 0), day="2026-10-14")
    (MAAEND / "debug" / "2026-10-14-1.log").write_text(
        "2026-10-14 10:58:12 INFO  [App] 检测到待安装更新: v9.9.9\n2026-10-14 10:58:14 INFO  [App] 更新安装完成\n",
        encoding="utf-8")
    e14 = _engine()
    for rec in collector.scan(HISTORY, {x["run_id"] for d in ("2026-10-12", "2026-10-13")
                                        for x in e.state.read_ledger(d)} | {r.run_id for r in got}, MAAEND):
        if rec.run_id.startswith("2026-10-14/"):
            handle._handle(e14, rec)
    row = {x["run_id"]: x for x in e14.state.read_ledger("2026-10-14")}.get("2026-10-14/endfield/MaaEnd-06-58-11") or {}
    check("booked, failed, with AUTO-MAS's words, not relabelled",
          (row.get("ok"), row.get("failed_tasks"), (row.get("raw") or {}).get("maaend_update_restart"), row.get("transitional")),
          (False, [upd_fail], None, False))
    print("\n[an unknown prefix is not judged a success]")
    grab.recs.clear()
    r = judge("MaaEnd-01-00-06", "[新阶段] Success!")
    check("booked as a failure with AUTO-MAS's words", (r.ok, r.failed_tasks), (False, ["[新阶段] Success!"]))
    check("one technical-log line naming the prefix, no group warning",
          (len(update_infos("[新阶段]")), collector_lines(logging.WARNING)), (1, []))
    judge("MaaEnd-01-00-06", "[新阶段] Success!")
    check("not repeated on the next read", len(update_infos("[新阶段]")), 1)


def _part_maaend_update_restart():
    """A MaaEnd attempt spent installing its own update is not a game failure; healed, it is not pushed."""
    TMP = tmpdir()
    AUTOMAS = TMP / "AUTO-MAS"
    write_mas_yaml(AUTOMAS, queues=[], scripts=[])
    (TMP / "history").mkdir()
    MAAEND = TMP / "maaend"
    (MAAEND / "debug").mkdir(parents=True)
    _relay_env(ARK_HISTORY_DIR=TMP / "history", ARK_AUTOMAS_DIR=AUTOMAS, ARK_MAAEND_DIR=MAAEND, ARK_STATE_DIR=TMP / "state")
    from ark_relay.core import ledger as core
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import outcome
    from ark_relay.features.collector_maaend import update_restart_version

    handle = _quiet_handle()

    def at(hh, mm, ss=0, day=1):
        return datetime(2026, 10, day, hh, mm, ss, tzinfo=SERVER_TZ)

    def mxu_log(name, lines):
        (MAAEND / "debug" / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    mxu_log("2026-10-01-3.log", ["2026-10-01 15:24:11 INFO  [App] 检查更新: MaaEnd, 当前版本: v2.31.0-beta.5, 频道: beta",
                                 "2026-10-01 15:24:12 INFO  [App] 发现新版本: v2.31.0-beta.6",
                                 "2026-10-01 15:24:14 INFO  [App] 已保存待安装更新信息: v2.31.0-beta.6"])
    mxu_log("2026-10-01-4.log", [
        "2026-10-01 16:11:06 INFO  [App] 检测到待安装更新: v2.31.0-beta.6",
        "2026-10-01 16:11:06 INFO  [App] 开始安装更新: D:/ark/maaend/cache\\10697.zip -> D:\\ark\\maaend",
        "2026-10-01 16:11:07 INFO  [App] 增量更新: deleted=0, added=0, modified=4",
        "2026-10-01 16:11:07 INFO  [App] 更新安装完成",
        "2026-10-01 16:11:07 INFO  [App] 已清除待安装更新信息"])
    FIFTEEN = ["赠送干员礼物", "装备制造", "拜访好友", "基建任务", "信用点购物", "转交委托", "据点交易",
               "环境监测", "自动囤货", "售卖弹性物资", "购买稳定物资", "协议空间", "选剑演武", "自动采集", "日常奖励领取"]
    MID = "2026-10-01/endfield/MaaEnd-12-10-02"
    CRASH = "2026-10-01/endfield/MaaEnd-11-23-07"

    def runs(with_success=True):
        out = [RunRecord(run_id=CRASH, script="MaaEnd", user="endfield", started=at(15, 24, 12), finished=at(16, 10, 0),
                         ok=False, failed_tasks=["MaaEnd 进程超时"], raw={"maaend_result": "MaaEnd 进程超时"}),
               RunRecord(run_id=MID, script="MaaEnd", user="endfield", started=at(16, 11, 6), finished=at(16, 11, 6),
                         ok=False, failed_tasks=list(FIFTEEN), raw={"maaend_result": "MaaEnd 部分任务执行失败: 🎁赠送干员礼物"})]
        if with_success:
            out.append(RunRecord(run_id="2026-10-01/endfield/MaaEnd-12-11-12", script="MaaEnd", user="endfield",
                                 started=at(16, 12, 15), finished=at(16, 58, 22), ok=True, failed_tasks=[],
                                 raw={"maaend_result": "Success!", "tasks_done": ["日常奖励领取"],
                                      "tasks_evidence": {"日常奖励领取": "获得 通行证经验 ×2000"}}))
        return out

    def replay(with_success=True):
        e = _engine()
        for r in runs(with_success):
            handle._handle(e, r)
        return e

    def row(e, run_id):
        return {x["run_id"]: x for x in e.state.read_ledger("2026-10-01")}[run_id]
    print("[the reader: only the attempt that installed counts]")
    mxu_log("2026-10-02-1.log", ["2026-10-02 10:00:50 INFO  [App] 检测到待安装更新: v9.9.9",
                                 "2026-10-02 10:00:51 INFO  [App] 更新安装完成"])
    for label, maaend, start, want in (
            ("16:11:06 attempt installed beta.6", MAAEND, at(16, 11, 6), "v2.31.0-beta.6"),
            ("15:24 attempt only downloaded", MAAEND, at(15, 24, 12), ""),
            ("no MaaEnd dir", None, at(16, 11, 6), ""),
            ("an attempt killed 50 s before the next one installs is not the one", MAAEND, at(9, 20, day=2), ""),
            ("the attempt that started at 10:00:50 is", MAAEND, at(10, 0, 50, day=2), "v9.9.9"),
            ("install line too long after the start does not count", MAAEND, at(10, 0, 0, day=2), "")):
        check(label, update_restart_version(maaend, start), want)
    print("\n[10-01 replay: crash, update restart, success -> the update attempt is not a failure]")
    e = replay()
    e._flush_pending()
    mid = row(e, MID)
    check("booked as an update restart", (mid.get("raw") or {}).get("maaend_update_restart"), "v2.31.0-beta.6")
    check("transitional in the ledger", mid.get("transitional"), True)
    check("its failure names the update, not 15 tasks", mid.get("failed_tasks"),
          ["MaaEnd 装新版 v2.31.0-beta.6 后自己重启，这一次重试被用掉"])
    check("real failure healed by rerun pushes ⚠️ straight to group",
          [(t, a) for t, _, a in e.notifier.sent], [("⚠️ MaaEnd 中途失败过，重试后成功", True)])
    check("nothing left held", (dict(e._pending), hasattr(e, "_recovered")), ({}, False))
    print("\n[daily report: whitelist omits both failed crash row and update restart row (details in tech)]")
    entries = e.state.read_ledger("2026-10-01")
    kinds = core.episode_kinds(entries)
    check("16:11 update restart is the episode", kinds.get(MID), "update")
    check("15:24 crash is not folded into it", kinds.get(CRASH), None)
    check("15:24 reads as failed then retried", core.retried_notes(entries).get(CRASH),
          "MaaEnd 进程超时　后来在 16:12（东京 17:12）开始的那趟重试里做成了")
    tech: list = []
    title, body = core.format_daily("2026-10-01", entries, tech=tech)
    check("crash row and update row are strictly omitted from daily report",
          (any(ln.startswith("↻ 终末地") for ln in body.splitlines()),
           any(ln.startswith("↪️ 终末地") for ln in body.splitlines()), "不算失败" in body), (False, False, False))
    check("the version goes to the technical log, not the report",
          ("v2.31.0-beta.6" in body, any("MaaEnd 装新版 v2.31.0-beta.6 后自己重启" in t for t in tech)), (False, True))
    print("\n[the title stays neutral when failures exist: never false 全绿 and never leaks error words]")
    okww = [{"run_id": f"o{i}", "script": "OK-WW", "user": "wuwa", "started": at(h, 0).isoformat(),
             "finished": at(h + 2, 0).isoformat(), "ok": False, "failed_tasks": ["OK-WW 运行超时"], "raw": {}}
            for i, h in enumerate((9, 11, 13))]
    done = dict(entries[-1], incomplete="MaaEnd 这一轮有 2 项没干成")
    check("title", core.format_daily("2026-10-01", okww + entries[:-1] + [done])[0], "📋 10-01 · 今日日报")
    print("\n[a timeout clears only itself: a named task still undone keeps the record failed]")
    mixed = [dict(entries[0], failed_tasks=["MaaEnd 进程超时", "据点交易"]),
             dict(entries[-1], raw=dict(entries[-1]["raw"], tasks_done=["赠送干员礼物"]))]
    check("据点交易 not done later -> not retried", core.retried_notes(mixed), {})
    mixed[1]["raw"]["tasks_done"].append("据点交易")
    check("据点交易 done later -> retried", bool(core.retried_notes(mixed)), True)
    print("\n[all tasks done, MaaEnd did not exit: not 「没干完」, named as such]")
    own = "2026-10-01 16:12:28 INFO  [Task] 实例 AUTO-MAS: 开始执行任务, 数量: 2\n"
    hung_log = own + ("[2026-10-01 16:12:29] 任务开始: 🎁赠送干员礼物\n[2026-10-01 16:14:10] 任务完成: 🎁赠送干员礼物\n"
                      "[2026-10-01 16:58:19] 任务开始: ❌关闭游戏（PC）\n[2026-10-01 16:58:22] 任务完成: ❌关闭游戏（PC）\n")
    shot = ["2026.10.01-16.44.46.960___MapNavigatorObstacleDevice_InteractPost.png"]
    history_only = hung_log.replace(own, "")            # 09-17 truncated shape: MaaEnd's own log not read
    crashed = hung_log.replace("数量: 2", "数量: 16")     # crashed between tasks: 16 scheduled, 2 began and finished
    unfinished = lambda log, own_log: "MaaEnd 跑完" in [  # noqa: E731
        c.label for c in outcome.maaend_checks(log, [], own_log=own_log) if not c.ok]
    for label, got, want in (
            ("no-exit detected", outcome.maaend_no_self_exit(hung_log, own_log=True), True),
            ("checks pass when no unclassified error screenshot",
             outcome.summarize(outcome.maaend_checks(hung_log, [], own_log=True), "MaaEnd"), None),
            ("retried non-stuck on_error screenshot on completed run stays green",
             outcome.summarize(outcome.maaend_checks(hung_log, shot, own_log=True), "MaaEnd"), None),
            ("a failed task is still a failure",
             outcome.maaend_no_self_exit(hung_log + "[2026-10-01 16:59:00] 任务失败: 🧺自动采集\n", own_log=True), False),
            ("own log not read -> not 「all done」", outcome.maaend_no_self_exit(history_only, own_log=False), False),
            ("own log not read -> still 「MaaEnd 跑完」 failed", unfinished(history_only, False), True),
            ("unstarted scheduled tasks -> not 「all done」", outcome.maaend_no_self_exit(crashed, own_log=True), False),
            ("…and 「MaaEnd 跑完」 failed", unfinished(crashed, True), True)):
        check(label, got, want)
    hung = dict(entries[-1], raw=dict(entries[-1]["raw"], maaend_no_self_exit=29))
    hung.pop("incomplete", None)
    hung_tech: list = []
    t_hung, b_hung = core.format_daily("2026-10-01", okww + entries[:-1] + [hung], tech=hung_tech)
    # Not exiting by itself is the relay's own wrap-up (it closed it): technical log, not title or row.
    check("title", t_hung, "📋 10-01 · 今日日报")
    check("no 「没干完」 anywhere", "没干完" in t_hung + b_hung, False)
    check("the technical log says it, the report does not",
          (any("终末地任务全完成，但跑完没自己退出（空等 29 分钟）" in t for t in hung_tech), "没自己退出" in b_hung), (True, False))
    print("\n[the idle minutes come from AUTO-MAS's own result line, onto the ledger]")
    (TMP / "debug").mkdir(exist_ok=True)
    (TMP / "debug" / "app.log").write_text(
        "2026-10-01 17:27:43.100 | INFO     | MaaEnd 自动代理 | MaaEnd 任务结果: Success!, 日志锁已释放\n", encoding="utf-8")
    e9 = _engine()
    last = runs()[-1]
    e9.state.append_ledger(last)
    handle._mark_no_self_exit(e9, last)
    check("16:58:22 -> 17:27:43 = 29 minutes on the ledger", (row(e9, last.run_id).get("raw") or {}).get("maaend_no_self_exit"), 29)
    print("\n[the update ate the last attempt -> nothing got it done: one alarm for the shift; the ledger says it]")
    e = replay(with_success=False)
    e._flush_pending()
    got = [(t, b) for t, b, a in e.notifier.sent if a]
    check("one alarm", len(got), 1)
    check("it names the game and says no make-up ran",
          bool(got) and got[0][0].startswith("❌ 终末地") and "没补跑：没等到补跑就过了零点" in got[0][1], True)
    check("no longer held", dict(e._pending), {})
    e._flush_pending()
    check("a second tick says nothing more", len([1 for *_x, a in e.notifier.sent if a]), 1)
    check("the ledger names the update", (row(e, MID).get("raw") or {}).get("maaend_update_restart"), "v2.31.0-beta.6")
    check("the update attempt is counted: 2 attempts", handle._attempts(e, runs(False)[-1], "2026-10-01"), 2)
    print("\n[no install lines in MXU's log -> an ordinary failure, as before]")
    mxu_log("2026-10-01-4.log", ["2026-10-01 16:11:06 INFO  [App] 启动"])
    mid = row(replay(with_success=False), MID)
    check("not marked", (mid.get("raw") or {}).get("maaend_update_restart"), None)
    check("keeps AUTO-MAS's 15 tasks", len(mid.get("failed_tasks") or []), 15)


def _part_maaend_update_restart_never_final():
    """A done MaaEnd round followed by MaaEnd restarting into its new build never ends in an alarm."""
    TMP = tmpdir()
    MAAEND = TMP / "maaend"
    (MAAEND / "debug").mkdir(parents=True)
    (TMP / "history").mkdir()
    _relay_env(ARK_HISTORY_DIR=TMP / "history", ARK_MAAEND_DIR=MAAEND, ARK_STATE_DIR=TMP / "state")
    handle = unresolved = _quiet_handle()
    MACHINE = _shifts_automas([_MORNING, ("晚班", ["21:30"], ["MAA"])])

    from _fakes import Notes2

    class Notes(Notes2):
        def send_group(self, title, body=""):
            self.sent.append((title, body, True))
            return []

    # Every ark.* line with its level: a WARNING / ERROR one reaches the group (errwatch).
    LINES = _Recs()
    ARK = logging.getLogger(handle.log.name.rsplit(".", 1)[0])
    ARK.addHandler(LINES)
    ARK.setLevel(logging.DEBUG)
    _mxu_install(MAAEND, _t(4, 9, 50, 53), "v2.32.0-beta.1")
    _mxu_install(MAAEND, _t(5, 11, 30, 14), "v2.32.0-beta.2")

    def drive(recs, flushes=2):
        e = _engine(Notes(), automas=MACHINE, maaend=MAAEND, alert_key=False)
        LINES.recs.clear()
        for r in recs:
            handle._handle(e, r)
        for _ in range(flushes):
            e._flush_pending()
        return e

    def said(fragment):
        return any(fragment in m for m in LINES.msgs())

    def quiet(e, label=""):
        """No alarm, no 「最终失败」, only the update-after-done WARNING (errwatch pushes each WARNING)."""
        loud = LINES.msgs(logging.WARNING)
        check(f"{label}no alarm of any kind went to the group", [ti for ti, _, a in e.notifier.sent if a], [])
        check(f"{label}no 「最终失败」", said("最终失败"), False)
        check(f"{label}only the update-after-done WARNING (no config errors or extra faults)",
              (len(loud), bool(loud) and "前面那趟已经做完" in loud[0]), (1, True))

    S4, R4 = _success(4, "05-26-41", _t(4, 9, 26, 41), 23), _restart(4, "05-50-53", _t(4, 9, 50, 53))
    S5, R5 = _success(5, "06-39-48", _t(5, 10, 39, 48), 49), _restart(5, "07-30-14", _t(5, 11, 30, 14))
    for S, R, mins in ((S4, R4, 23), (S5, R5, 49)):
        print(f"\n[{S.run_id} done, then {R.run_id} restarts into its new build, then the push step]")
        e = drive([S, R])
        check("the round was booked silently (「✅ … 静默记账」)", said(f"✅ MaaEnd {S.run_id}（{mins} 分钟）静默记账"))
        quiet(e)
        check("nothing held for a later push", dict(e._pending), {})
    print("\n[the shift could not be looked up when the restart landed: held; the push step lets it go]")
    real = unresolved.done_in_shift
    calls = []

    def flaky(eng, rec):
        calls.append(rec.run_id)
        if len(calls) == 1:
            raise OSError("ledger busy")
        return real(eng, rec)

    unresolved.done_in_shift = flaky
    try:
        e = drive([S4, R4], flushes=0)
        check("held when the lookup failed", list(e._pending), [("MaaEnd", "endfield")])
        e._flush_pending()
        e._flush_pending()
    finally:
        unresolved.done_in_shift = real
    check("let go at the push step: nothing held", dict(e._pending), {})
    check("no alarm went to the group", [ti for ti, _, a in e.notifier.sent if a], [])
    check("no 「最终失败」", said("最终失败"), False)
    check("the log says why", said(f"{R4.run_id} 前面那趟已经做完（{S4.run_id}）"))
    check("the ledger books the restart as the update",
          ({x["run_id"]: x for x in e.state.read_ledger("2026-10-04")}[R4.run_id].get("raw") or {})
          .get("maaend_update_after_done"), S4.run_id)
    print("\n[the restart lands first, the done round after it]")
    e = drive([R5, S5])
    quiet(e)
    check("nothing held", (dict(e._pending), hasattr(e, "_recovered")), ({}, False))
    print("\n[every task of the restart failed at once (the 「never got into the game」 shape)]")
    R = _restart(4, "05-50-53", _t(4, 9, 50, 53), raw={"maaend_unreachable_shape": True})
    e = drive([S4, R])
    check("no 「像没进游戏…按普通失败处理」 WARNING about the restart",
          [m for m in LINES.msgs(logging.WARNING) if "像没进游戏" in m], [])
    quiet(e)
    check("the record carries no 「never got in」 note for an alarm", R.raw.get("maaend_unreachable_shape"), None)


def _part_maaend_watchdog_onepush():
    """One MaaEnd hang the watchdog ends, one group message (验收 2026-10-11 22:5x)."""
    TMP = tmpdir()
    _relay_env(ARK_STATE_DIR=TMP / "state")
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import errwatch

    RUNNING = _scripts_snap(("MaaEnd", "运行"))
    MAAEND_PID = _PID
    ALL_UP = [p for p in _ALL_UP if p[0] != "python.exe"]
    ROBOT = "企业微信机器人"
    ARK_LOGGER = logging.getLogger(errwatch.ARK)

    class Notes:
        """The relay's notifier: `refuse` returns errors, `fallback` delivers by Server酱 instead of the robot."""

        def __init__(self, refuse=False, fallback=False):
            self.sent, self.refuse, self.fallback = [], refuse, fallback

        def send(self, title, body="", **kw):
            self.sent.append(title)
            return [f"{ROBOT}：拒收", "Server酱：拒收"] if self.refuse else []

        def went_to_group(self):
            return not self.fallback

    class Refuses:
        """errwatch's own notifier: the group refuses, so what it queues stays queued (readable)."""

        def send_group(self, title, body):
            return [f"{ROBOT}：拒收"]

        def send(self, title, body, **kw):
            return ["拒收"]

    class Rig(_Rig):
        def __init__(self, notes=None, **kw):
            super().__init__(notes or Notes(), snap=RUNNING, procs=ALL_UP, drop_killed=True, **kw)
            self.h = errwatch.ErrorKindAlert(Refuses(), state_dir=tmpdir() / "ew", known={}, retry=(3600.0,),
                                             fallback_after=1e9)
            ARK_LOGGER.addHandler(self.h)

        def group(self):
            """Everything that went or would go to the group: the watchdog's own sends, then errwatch's queue."""
            return list(self.notes.sent) + [str(x.get("line"))[:40] for x in self.h.pending()]

        def done(self):
            ARK_LOGGER.removeHandler(self.h)
            self.h.close()
    print("[2026-10-01 go-service crash -> MaaEnd ended: one group message, the ⚠️]")
    r = Rig()
    r.crash()
    check("ended MaaEnd and its plugins", r.killed, [MAAEND_PID, 21932, 21940])
    check("group: the ⚠️ only", r.group(), [texts.MAAEND_STUCK_KILLED])
    r.run_for(600)
    check("nothing more for the same PID", r.group(), [texts.MAAEND_STUCK_KILLED])
    r.done()
    print("\n[maafw.log stood still 10 minutes -> ended: one group message]")
    r = Rig()
    r.run_for(300, new_lines=50, stamp="2026-10-01 15:30:03")
    r.run_for(600)
    check("ended", r.killed[:1], [MAAEND_PID])
    check("group: the ⚠️ only", r.group(), [texts.MAAEND_STUCK_KILLED])
    r.done()
    print("\n[go-service gone + log stalled twice 60 s apart -> ended: one group message]")
    r = Rig()
    r.run_for(240, new_lines=20)
    r.procs = [p for p in ALL_UP if p[0] != "go-service.exe"]
    r.step(60, new_lines=0)
    r.step(60, new_lines=0)
    check("ended MaaEnd and cpp-algo", r.killed, [MAAEND_PID, 21940])
    check("group: the ⚠️ only", r.group(), [texts.MAAEND_STUCK_KILLED])
    r.done()
    print("\n[the kill did not take -> the ⚠️ 没能结束, once]")
    r = Rig(kill_ok=False, state_dir=tmpdir() / "relaystate")
    r.crash()
    check("group: ⚠️ 没能结束 only, no 「卡死」 WARNING", [t[:12] for t in r.group()], [texts.MAAEND_STUCK_KILL_FAILED[:12]])
    r.done()

    for label, notes in (("the ⚠️ send was refused -> the WARNING is pushed instead", Notes(refuse=True)),
                         ("the ⚠️ fell back to Server酱 -> the WARNING goes to the group", Notes(fallback=True))):
        r = Rig(notes)
        r.crash()
        check(f"{label}: errwatch queues the 「卡死」 WARNING", [x[:9] for x in r.group()[1:]], ["MaaEnd 卡死"])
        r.done()
    print("\n[a kill restarts the shift's overrun clock, as MAA's does; a failed kill leaves no mark]")
    for kill_ok, want in ((True, True), (False, None)):
        sd = tmpdir() / "relaystate-mark"
        r = Rig(kill_ok=kill_ok, state_dir=sd)
        r.dog.wall = lambda: datetime(2026, 11, 8, 10, 31, 5, tzinfo=SERVER_TZ)
        r.crash()
        r.run_for(600)
        marks = StateStore(sd).get("marks", "alerted:2026-11-08")
        if kill_ok:
            check("killed", bool(r.killed), True)
            check("「超时|MaaEnd|10:31:05」 is left for runwatch.retry_clock", "超时|MaaEnd|10:31:05" in (marks or []), want)
        else:
            check("a failed kill leaves no mark (nothing restarts)", marks, want)
        r.done()


def _maaend_nodes(nodes: dict) -> Path:
    """A MaaEnd folder whose resource/pipeline/nodes.json holds `nodes`."""
    d = tmpdir()
    (d / "resource" / "pipeline").mkdir(parents=True)
    (d / "resource" / "pipeline" / "nodes.json").write_text(json.dumps(nodes, ensure_ascii=False), encoding="utf-8")
    return d


def _spmed_alarms(maaend_dir) -> list:
    """What the boot stage pushes about the booster for this MaaEnd folder."""
    import boot_stages
    from ark_relay.core import mastercfg, texts
    real = mastercfg.prune_maaend_orphans
    mastercfg.prune_maaend_orphans = lambda *a: ([], "")
    try:
        n = _N()
        cfg = types.SimpleNamespace(maaend_dir=str(maaend_dir), automas_dir=None, state_dir=str(tmpdir()))
        boot_stages._stage_reenable_maaend(cfg, n, Log())
        return [t for t, a in n.sent if t == texts.SPMED_UNRECOGNISED and a]
    finally:
        mastercfg.prune_maaend_orphans = real


def _spmed_shape(label, d, want, alarms):
    from ark_relay.features import gameupdate
    check(f"{label}：判成 {want}", gameupdate.spmed_shape(d), want)
    check(f"{label}：开机报群 {alarms} 条", len(_spmed_alarms(d)), alarms)


def _part_spmed_kept_off_push():
    """应急理智加强剂 is never kept off; a booster step the relay cannot recognise rings the group at every boot."""
    _stub_win32(*_WIN32)
    import boot_stages
    from ark_relay.core import mastercfg, notify, texts
    from ark_relay.features import gameupdate as gu

    class Notifier:
        def __init__(self):
            self.sent = []

        def send(self, title, body, **k):
            self.sent.append((title, body, bool(k.get("alert"))))

    class LogLines:
        def __init__(self):
            self.lines = []

        def __getattr__(self, level):     # info / warning / exception
            return lambda *a, **k: self.lines.append((level, a))

    mastercfg.prune_maaend_orphans = lambda *a: ([], "")
    mastercfg.migrate_maaend_options = lambda *a: ([], "")
    SRC = _fix("maaend-v2.30.0-beta.4-spmed")
    nodes = json.loads((SRC / "resource" / "pipeline" / "nodes.json").read_text(encoding="utf-8"))
    for gone in ("AutoUseSpMedicationQuickUse", "__AutoUseSpMedicationUseEmergencySpBooster"):
        nodes.pop(gone, None)
    maaend = _maaend_nodes(nodes)
    shutil.copy(SRC / "interface.json", maaend / "interface.json")
    doc = json.loads(_fix("maaend-2026-09-10/master-before.json").read_text(encoding="utf-8"))
    doc["instances"][0]["tasks"].append({"taskName": "AutoUseSpMedication", "enabled": True,
                                         "enabledByController": {"Win32-Front": True}})
    automas = _put_master(doc, indent=2)
    (automas.parent / "state").mkdir()
    cfg = types.SimpleNamespace(automas_dir=automas, maaend_dir=maaend, state_dir=automas.parent / "state")
    before = _master_file(automas).read_bytes()
    TITLE = texts.SPMED_UNRECOGNISED
    print("[the booster step under neither of its names - every boot rings the group, the task is left on]")
    for boot in (1, 2, 3):
        n = Notifier()
        boot_stages._stage_reenable_maaend(cfg, n, LogLines())
        check(f"boot {boot}: one push, to the group", [(t, a) for t, _b, a in n.sent], [(TITLE, True)])
    check("the master is not touched", _master_file(automas).read_bytes() == before, True)
    check("the title routes to the group", notify.route_of(TITLE, alert=True), "group")
    body = n.sent[-1][1] if n.sent else ""
    check("the text is plain Chinese", texts.plain(body), [])
    check("the text says the task stays on", "一直开着，中继不会关它" in body, True)
    check("not the old info title", [t for t, _b, _a in n.sent if "没能确认" in t], [])
    print("\n[the check failing does not take the stage down]")
    gu.spmed_check = lambda cfg: (_ for _ in ()).throw(OSError("磁盘读不了"))
    n, lg = Notifier(), LogLines()
    boot_stages._stage_reenable_maaend(cfg, n, lg)
    check("logged as an exception, nothing pushed", ([x[0] for x in lg.lines if x[0] == "exception"], n.sent),
          (["exception"], []))


def _part_spmed_v232():
    """The booster's confirm step under its v2.32 name is the fixed shape: no boot alarm."""
    _stub_win32(*_WIN32)
    live = tmpdir() / "maaend"
    shutil.copytree(_fix("maaend-v2.32-spmed"), live)
    _spmed_shape("v2.32 的真实节点（机器上的 nodes.json）", live, "fixed", 0)
    broken_inline = {"param": {"expected": ["使用"]}, "type": "OCR"}   # 09-03: inline OCR with no recognition of its own
    for name in ("AutoUseSpMedicationQuickUse", "__AutoUseSpMedicationUseEmergencySpBooster"):
        _spmed_shape(f"09-03 那种坏写法 {name}", _maaend_nodes({name: {"recognition": {
            "param": {"all_of": ["YellowConfirmButtonType2", broken_inline]}, "type": "And"}}}), "broken", 1)
    _spmed_shape("两个名字都没有", _maaend_nodes({"SomethingElse": {}}), "missing", 1)
    _spmed_shape("旧名字下修好的写法（PR #5453）", _maaend_nodes({"AutoUseSpMedicationQuickUse": {"recognition": {
        "param": {"all_of": ["YellowConfirmButtonType2", {"recognition": {"param": {"expected": ["使用"]}, "type": "OCR"}}]},
        "type": "And"}}}), "fixed", 0)
    for label, all_of in (("all_of 空的", []), ("all_of 里有个数字", ["YellowConfirmButtonType2", 3])):
        _spmed_shape(label, _maaend_nodes({"__AutoUseSpMedicationUseEmergencySpBooster": {
            "recognition": {"param": {"all_of": all_of}, "type": "And"}}}), "unknown", 1)


def _part_spmed_v233_rc1():
    """The booster's confirm step in MaaEnd v2.33.0-rc.1 (OCR on the dialog's button region) is known-good."""
    _stub_win32(*_WIN32)
    LIVE = _fix("maaend-v2.33.0-rc.1-spmed")
    for label, src, want in (("v2.33.0-rc.1 的真实节点", LIVE, "ocr"), ("v2.32 的老写法", _fix("maaend-v2.32-spmed"), "fixed")):
        d = tmpdir() / "maaend"
        shutil.copytree(src, d)
        _spmed_shape(label, d, want, 0)
    NAME = "__AutoUseSpMedicationUseEmergencySpBooster"
    rc1 = json.loads((LIVE / "resource" / "pipeline" / "nodes.json").read_text(encoding="utf-8"))

    def variant(edit, name=NAME):
        node = json.loads(json.dumps(rc1[NAME]))
        edit(node)
        return _maaend_nodes({name: node})

    def param(**kw):
        return lambda n: n["recognition"]["param"].update(**kw)
    print("[和 rc.1 不一样的文字识别写法：认不出，报群]")
    for label, edit in (
            ("没有 roi（会点到背后奖励页的领取）", lambda n: n["recognition"]["param"].pop("roi")),
            ("roi 不是四个数", param(roi=[860, 465, 300])),
            ("expected 是空的", param(expected=[])),
            ("没有点击动作", lambda n: n.pop("action")),
            ("识别类型不是 OCR", lambda n: n["recognition"].update(type="TemplateMatch")),
            ("认的字是「领取」（背后奖励页的按钮）", param(expected=["领取"])),
            ("认的字是任意文字", param(expected=[".*"])),
            ("确认之外还认「领取」", lambda n: n["recognition"]["param"]["expected"].append("领取")),
            ("认的字里没有「确认」", param(expected=["(?i)Confirm"])),
            ("roi 是全屏", param(roi=[0, 0, 1280, 720])),
            ("roi 是 [0,0,0,0]（框架当全屏）", param(roi=[0, 0, 0, 0])),
            ("roi 挪到左上角", param(roi=[0, 0, 10, 10])),
            ("roi 上游微调过", param(roi=[860, 465, 300, 100])),
            ("roi 带小数", param(roi=[860.0, 465, 300, 90])),
            ("roi 是节点名", param(roi="SomeNode")),
            ("expected 是一个字符串", param(expected="确认")),
            ("识别结果取反", lambda n: n.update(inverse=True)),
            ("节点被停用", lambda n: n.update(enabled=False)),
            ("点击位置另给（target）", lambda n: n.update(target=[100, 100, 10, 10])),
            ("点击位置偏移（target_offset）", lambda n: n.update(target_offset=[0, 300, 0, 0])),
            ("OCR 里又夹了 all_of", param(all_of=["X"])),
            ("type/param 摊平（九月那种错写法）", lambda n: n.update(
                recognition={"type": "OCR", "roi": [860, 465, 300, 90], "expected": ["确认"]})),
            ("action 写成 {type: Click}", lambda n: n.update(action={"type": "Click"})),
            ("同样的写法挂在 v2.32 以前的旧名字下", None)):
        d = variant(lambda n: None, name="AutoUseSpMedicationQuickUse") if edit is None else variant(edit)
        _spmed_shape(label, d, "unknown", 1)
    print("[识别结果不取反、节点明写启用、v2.36.0 扩大的确认框：照样认得]")
    for label, edit in (("inverse: false", lambda n: n.update(inverse=False)),
                        ("enabled: true", lambda n: n.update(enabled=True)),
                        ("v2.36.0 roi [860,465,390,120] (PR #6933)", param(roi=[860, 465, 390, 120]))):
        _spmed_shape(label, variant(edit), "ocr", 0)


def _part_essence_filler_main():
    """基质刷取: tick 唤月 next to 玉中身 (target mode); once every ticked weapon's essence is owned,
    switch to filler mode (刷垫子) by itself."""
    TMP = tmpdir()
    AUTOMAS = TMP / "AUTO-MAS"
    write_mas_yaml(AUTOMAS, queues=[], scripts=[])
    (AUTOMAS / "debug").mkdir()
    SID = "59da8762-8fa7-4260-8aee-10f9ca00097a"
    MASTER = _master_file(AUTOMAS, SID)
    MASTER.parent.mkdir(parents=True)
    (TMP / "history").mkdir()
    _relay_env(ARK_HISTORY_DIR=TMP / "history", ARK_AUTOMAS_DIR=AUTOMAS, ARK_STATE_DIR=TMP / "state")

    from ark_relay.core import engine as eng_mod
    from ark_relay.core import ledger as core
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch, essence, friend_events, handle
    from ark_relay.features.collector_maaend import parse_maaend_log

    FIX = _fix("maaend-v2.33-essence")
    HIST_LOG = _replay("2026-10-16/endfield/MaaEnd-09-53-33.log").read_text(encoding="utf-8")
    MET_LINE, GENERIC = "勾选武器的基质均已满足", "基质目标已满足或任务结束"
    DAY = "2026-10-16"
    PENDING = (essence.SECTION, essence.PENDING)

    CATCH = _Recs(logging.INFO)
    logging.getLogger(errwatch.ARK).addHandler(CATCH)
    logging.getLogger(errwatch.ARK).setLevel(logging.INFO)
    handle._weekly_gates = lambda eng, r: None
    handle._ship_evidence = lambda eng, r: ""      # no bundle upload in a test

    def alarms() -> list[tuple]:
        return [getattr(r, errwatch.ALARM) for r in CATCH.recs if r.levelno >= logging.WARNING and hasattr(r, errwatch.ALARM)]

    def build(maaend_dir: Path = FIX):
        cfg = Config()
        cfg.state_dir = TMP / "state"
        cfg.state_dir.mkdir(exist_ok=True)
        cfg.automas_dir = AUTOMAS
        cfg.maaend_dir = maaend_dir
        e = eng_mod.Engine(cfg, source=_Src(), state=State(cfg.state_dir), notifier=_Notes())
        e._scripts_running = lambda: False
        e._verify_outcome = lambda r: None
        return e

    def record(stem: str, log_text: str = HIST_LOG) -> RunRecord:
        run_id = f"{DAY}/endfield/MaaEnd-{stem}"
        f = TMP / f"{run_id.replace('/', '_')}.log"
        f.write_text(log_text, encoding="utf-8")
        return RunRecord(run_id=run_id, script="MaaEnd", user="endfield",
                         started=datetime(2026, 10, 16, 13, 54, 57, tzinfo=SERVER_TZ),
                         finished=datetime(2026, 10, 16, 14, 11, 39, tzinfo=SERVER_TZ), ok=True, raw=parse_maaend_log(f))

    def master() -> dict:
        return json.loads(MASTER.read_text(encoding="utf-8"))

    def ov(doc: dict) -> dict:
        return next(t for t in doc["instances"][0]["tasks"] if t["taskName"] == "AutoEssence")["optionValues"]

    def others(doc: dict) -> list:
        return [t for t in doc["instances"][0]["tasks"] if t["taskName"] != "AutoEssence"]

    def backups(tag: str) -> list[Path]:
        return sorted((TMP / "state" / "backups" / "mxu-MaaEnd.json").glob(f"mxu-MaaEnd.json.*-essence-{tag}.bak"))

    def put_master(doc: dict) -> None:
        MASTER.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    def ledger_raw(e, rec) -> dict:
        return next((x for x in e.state.read_ledger(DAY) if x["run_id"] == rec.run_id), {}).get("raw") or {}

    def mode() -> str:
        return ov(master())["AutoEssenceMenu"]["caseName"]

    shutil.copyfile(FIX / "master-1016.json", MASTER)
    real = master()
    cfg = build().cfg
    regions = json.loads((FIX / "tasks/AutoEssence/Location/ChooseLocation.json").read_text(encoding="utf-8"))
    all_regions = [c["name"] for c in regions["option"]["AutoEssenceChooseLocation"]["cases"]]
    r0 = ov(real)
    require("real master: target mode, only 玉中身 ticked, 刻写券 on, one region",
            r0["AutoEssenceMenu"]["caseName"] == "Target" and r0["AutoEssenceWeaponsClaymore"]["caseNames"] == ["wpn_claym_0018"]
            and "AutoEssenceWeaponsSword" not in r0 and r0["AutoEssenceDoOverride"]["value"] is True
            and r0["AutoEssenceChooseLocation"]["caseNames"] == ["WLSwordVaultDale"], repr(r0))
    print("[A: 勾上唤月（玉中身留着），只在没有任务在跑时]")
    require("refused while an AUTO-MAS task runs", essence.busy(cfg, lambda: True) == "AUTO-MAS 还有任务在跑")
    require("free when nothing runs", essence.busy(cfg, lambda: False) == "")
    res = essence.apply(cfg, essence.pick_weapons, "pick", ["wpn_claym_0018", "wpn_sword_0025"])
    after = master()
    a = ov(after)
    require("written, backup is the original bytes", res.changed and len(backups("pick")) == 1
            and backups("pick")[0].read_bytes() == (FIX / "master-1016.json").read_bytes(), res.note)
    require("单手剑 on with exactly 唤月 (not the default: every ★6 sword)",
            a["AutoEssenceWeaponTypeSword"] == {"type": "switch", "value": True}
            and a["AutoEssenceWeaponsSword"] == {"type": "checkbox", "caseNames": ["wpn_sword_0025"]}, repr(a))
    require("双手剑 still exactly 玉中身", a["AutoEssenceWeaponTypeClaymore"]["value"] is True
            and a["AutoEssenceWeaponsClaymore"]["caseNames"] == ["wpn_claym_0018"])
    require("手铳 / 施术单元 / 长柄武器 off", all(a[f"AutoEssenceWeaponType{t}"] == {"type": "switch", "value": False}
                                        for t in ("Pistol", "Wand", "Lance")))
    require("before/after printed", res.before == {"weapons": {"AutoEssenceWeaponsClaymore": ["wpn_claym_0018"]}}
            and res.after == {"weapons": {"AutoEssenceWeaponsClaymore": ["wpn_claym_0018"],
                                          "AutoEssenceWeaponsSword": ["wpn_sword_0025"]}}, f"{res.before} {res.after}")
    changed = {"AutoEssenceWeaponTypeSword", "AutoEssenceWeaponsSword"}
    require("nothing else in 基质刷取 changed (target mode kept)",
            {k: v for k, v in a.items() if k not in changed} == {k: v for k, v in r0.items() if k not in changed})
    require("the other tasks unchanged", others(after) == others(real))
    require("names from MaaEnd's language pack",
            essence.weapon_names(FIX, ["wpn_claym_0018", "wpn_sword_0025"]) == ["玉中身", "唤月"])
    loc_fb = TMP / "loc-fallback"
    (loc_fb / "locales" / "interface").mkdir(parents=True)
    (loc_fb / "locales" / "interface" / "zh_cn.json").write_text(
        json.dumps({"weapon.wpn_lance_0017": "★6 甜美交易"}, ensure_ascii=False), encoding="utf-8")
    require("weapon_names falls back to weapon.<id> without ★N prefix",
            essence.weapon_names(loc_fb, ["wpn_lance_0017"]) == ["甜美交易"])
    again = essence.apply(cfg, essence.pick_weapons, "pick", ["wpn_claym_0018", "wpn_sword_0025"])
    require("run again: nothing written, no second backup", not again.changed and len(backups("pick")) == 1, again.note)
    picked = master()
    print("[B: 只有通用那句「基质目标已满足或任务结束」：不切]")
    e = build()
    generic = "\n".join(x for x in HIST_LOG.splitlines() if MET_LINE not in x) + "\n"
    require("negative fixture keeps the generic line only", GENERIC in generic and MET_LINE not in generic)
    e._handle(record("generic", generic))
    e._essence_filler()
    require("master untouched, no backup", master() == picked and not backups("filler"))
    require("nothing pending", e.state.store.get(*PENDING) is None)
    print("[B: 10-16 那趟（勾选的都齐了）：有任务在跑就等，空了切成刷垫子]")
    rec = record("09-53-33")
    require("real record parsed as target met", rec.raw.get("maaend_essence_met") is True)
    e._handle(rec)
    require("pending after the record", (e.state.store.get(*PENDING) or {}).get("run_id") == rec.run_id)
    e._scripts_running = lambda: True
    e._essence_filler()
    require("busy: master untouched, still pending",
            master() == picked and not backups("filler") and e.state.store.get(*PENDING) is not None)
    e._scripts_running = lambda: False
    e._essence_filler()
    f = ov(master())
    require("random mode", f["AutoEssenceMenu"] == {"type": "select", "caseName": "Random"}, repr(f["AutoEssenceMenu"]))
    require("使用刻写券 off", f["AutoEssenceDoOverride"] == {"type": "switch", "value": False})
    require("every region, in MaaEnd's order", f["AutoEssenceChooseLocation"]["caseNames"] == all_regions
            and len(all_regions) == 12, repr(f["AutoEssenceChooseLocation"]))
    sw = {"AutoEssenceMenu", "AutoEssenceDoOverride", "AutoEssenceChooseLocation"}
    require("领取方式 / 循环 / 应急理智加强剂 / weapons untouched",
            {k: v for k, v in f.items() if k not in sw} == {k: v for k, v in ov(picked).items() if k not in sw})
    require("the other tasks unchanged", others(master()) == others(real))
    require("one backup, the master before the switch", len(backups("filler")) == 1
            and json.loads(backups("filler")[0].read_text(encoding="utf-8")) == picked)
    require("no group alarm", alarms() == [], repr(alarms()))
    require("no alarm_hold set by filler switch", e.state.store.get("shutdown", "alarm_hold") is None)
    qf = friend_events.FriendEventQueue(e.cfg.state_dir)
    ev = qf.pending()[0] if qf.pending() else {}
    require("switched: enqueues 1 endfield_essence_filler friend event to No1Urgot",
            len(qf.pending()) == 1 and {k: ev.get(k) for k in ("category", "game", "days_left", "recipient_wechat_id",
                                                              "event_id", "title")}
            == {"category": friend_events.CATEGORY_ENDFIELD_ESSENCE_FILLER, "game": "终末地", "days_left": None,
                "recipient_wechat_id": "No1Urgot", "event_id": f"endfield_essence_filler:{rec.run_id}",
                "title": texts.ESSENCE_FILLER_SWITCHED}
            and "玉中身" in ev.get("text", "") and "唤月" in ev.get("text", ""), repr(qf.pending()))
    require("pending cleared", e.state.store.get(*PENDING) is None)
    sw_raw = ledger_raw(e, rec).get(essence.RAW_KEY) or {}
    require("ledger line marked with the weapons' names", sorted(sw_raw.get("weapons") or []) == sorted(["玉中身", "唤月"]),
            repr(sw_raw))
    _t, body = core.format_daily(DAY, [next(x for x in e.state.read_ledger(DAY) if x["run_id"] == rec.run_id)])
    want = texts.essence_filler_on(sw_raw.get("weapons") or [])
    require("daily report says it once, plainly", body.count(want) == 1 and texts.ESSENCE_TARGET_MET not in body, body)
    require("plain language", texts.plain(want) == [] and texts.plain(texts.ESSENCE_FILLER_FAILED) == []
            and texts.plain(texts.essence_filler_failed("写进去之后读出来和写的不一样")) == [], repr(texts.plain(want)))
    print("[B: 再来一趟同样的记录 / 已经是刷垫子：什么都不动]")
    e._handle(rec)
    require("a record already acted on is not armed again", e.state.store.get(*PENDING) is None)
    filler = master()
    rec2 = record("later")
    e._handle(rec2)
    e._essence_filler()
    require("already filler mode: no write, no new backup", master() == filler and len(backups("filler")) == 1)
    require("... and no switch line for it", essence.RAW_KEY not in ledger_raw(e, rec2))
    require("already filler mode / replay: no extra friend event", len(qf.pending()) == 1, repr(qf.pending()))
    print("[他自己改回目标选择：不跟他拧，等下一次「都齐了」才再切]")
    put_master(picked)
    for _ in range(3):
        e._essence_filler()
    require("no record, no switch", master() == picked)
    rec3 = record("next")
    e._handle(rec3)
    e._essence_filler()
    require("the next target-met run switches again", mode() == "Random")
    require("second real switch enqueues a distinct friend event",
            len(qf.pending()) == 2 and qf.pending()[1]["event_id"] == f"endfield_essence_filler:{rec3.run_id}",
            repr(qf.pending()))
    print("[A 在刷垫子模式下拒绝（勾武器没意义）]")
    try:
        essence.apply(cfg, essence.pick_weapons, "pick", ["wpn_sword_0025"])
        require("refused outside target mode", False)
    except essence.Refused as exc:
        require("refused outside target mode", "不是「目标选择」" in str(exc), str(exc))
    print("[写不成：进群一次，不重试]")
    put_master(picked)
    empty = TMP / "no-maaend"
    empty.mkdir()
    e2 = build(empty)
    e2._handle(record("nodefs"))
    e2._essence_filler()
    e2._essence_filler()
    require("master untouched", master() == picked)
    require("one group alarm under its own title", [t for t, _ in alarms()] == [texts.ESSENCE_FILLER_FAILED], repr(alarms()))
    require("failed switch: no friend event enqueued for MaaEnd-nodefs",
            len(qf.pending()) == 2 and all("MaaEnd-nodefs" not in ev["event_id"] for ev in qf.pending()), repr(qf.pending()))
    print("[母本一时被占着（OSError）：下一轮再试，后来成了只进日报；连着 OS_ATTEMPTS 次才进群]")
    put_master(picked)
    CATCH.recs.clear()
    e3 = build()
    e3._handle(record("locked"))
    real_apply, held = essence.apply, [1]

    def locked(*a, **k):
        if held[0]:
            held[0] -= 1
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real_apply(*a, **k)

    essence.apply = locked
    try:
        e3._essence_filler()
        require("first try held: still pending, master untouched, nothing pushed",
                e3.state.store.get(*PENDING) is not None and master() == picked and alarms() == [], repr(alarms()))
        e3._essence_filler()
        require("next tick: switched", mode() == "Random")
        healed = [r for r in CATCH.recs if r.levelno == logging.INFO and "读写母本没成，这次成了" in r.getMessage()]
        ess_warns = [r for r in CATCH.recs if r.name == "ark.essence" and r.levelno >= logging.WARNING]
        require("transient retry recorded at INFO (no essence WARNING, no group alarm)",
                len(healed) == 1 and alarms() == [] and ess_warns == [], repr(CATCH.msgs()))
        require("……its first line is plain words", texts.plain(healed[0].getMessage().splitlines()[0]) == [])
        put_master(picked)
        CATCH.recs.clear()
        e3._handle(record("locked-2"))
        held[0] = essence.OS_ATTEMPTS
        for _ in range(essence.OS_ATTEMPTS):
            e3._essence_filler()
        require(f"{essence.OS_ATTEMPTS} in a row: given up, one group alarm",
                (e3.state.store.get(*PENDING), [t for t, _ in alarms()]) == (None, [texts.ESSENCE_FILLER_FAILED]),
                repr(alarms()))
    finally:
        essence.apply = real_apply


def _part_essence_filler_pushes_state():
    """After essence.step switches MaaEnd to filler mode, the phone page is told."""
    from ark_relay.features import essence

    class Store(dict):
        get = lambda self, s, k: dict.get(self, (s, k))  # noqa: E731
        set = lambda self, s, k, v: self.__setitem__((s, k), v)  # noqa: E731
        pop = lambda self, s, k: dict.pop(self, (s, k), None)  # noqa: E731

    pushed = []
    store = Store({(essence.SECTION, essence.PENDING): {"run_id": "r1", "day": "2026-11-08"}})
    eng = types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=None), _scripts_running=lambda: False,
                                state=types.SimpleNamespace(mark_raw=lambda *a: None), _push_state=pushed.append)
    essence._store = lambda e: store
    essence.busy = lambda cfg, running: ""
    essence.apply = lambda cfg, fn, label: types.SimpleNamespace(changed=True, names=[], before="a", after="b", note="")
    essence.weapon_names = lambda d, n: []
    essence.step(eng)
    check("switched: phone state pushed once", pushed, ["基质切刷垫子"])


def _part_scriptconfig_race_and_protocolspace_guard():
    """_automas_busy() covers AUTO-MAS 「设置脚本」 (ScriptConfig) even when runtime-snapshot omits it, master
    writes refuse to race it, and set_plan / write_maaend sync a stale enabledByController."""
    from ark_relay.core import engine as eng_mod
    from ark_relay.core import mastercfg
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import commands, sanity_plan

    root = tmpdir("r09-")
    automas, state_dir = root / "automas", root / "state"
    (automas / "debug").mkdir(parents=True)
    (automas / "config").mkdir(parents=True)
    applog = automas / "debug" / "app.log"

    def write_master(ps_ctl=None):
        """ProtocolSpace on, AutoEssence off; ps_ctl = ProtocolSpace's cached copy if it differs."""
        _put_master({"instances": [{"id": "automas", "name": "AUTO-MAS", "controllerName": "Win32", "tasks": [
            {"taskName": "ProtocolSpace", "enabled": True,
             "enabledByController": {"Win32": True if ps_ctl is None else ps_ctl}, "optionValues": {
                 "ProtocolSpaceTab": {"type": "select", "caseName": "OperatorProgression"},
                 "OperatorProgression": {"type": "select", "caseName": "T-Creds"}}},
            {"taskName": "AutoEssence", "enabled": False, "enabledByController": {"Win32": False}, "optionValues": {
                "AutoEssenceMenu": {"type": "select", "caseName": "Random"},
                "AutoEssenceChooseLocation": {"type": "checkbox", "caseNames": ["Hub"]}}}]}]}, automas, indent=2)

    def ps_flags():
        ps = mastercfg._maaend_task(_read_master(automas), "ProtocolSpace")
        return ps["enabled"], ps["enabledByController"]["Win32"]

    now = datetime.now(tz=SERVER_TZ).replace(microsecond=0)
    open_line = (f"{now - timedelta(minutes=2):%Y-%m-%d %H:%M:%S}.100 | INFO     | 业务调度 | "
                 "创建任务: ac990001-0000-1111-2222-333344445555, 模式: ScriptConfig, 触发来源: manual_task\n")
    close_line = (f"{now - timedelta(seconds=10):%Y-%m-%d %H:%M:%S}.200 | INFO     | 业务调度 | "
                  "任务结束: ac990001-0000-1111-2222-333344445555\n")
    saved_seen = dict(eng_mod._BUSY_SEEN)
    os.environ.update(ARK_AUTOMAS_DIR=str(automas), ARK_STATE_DIR=str(state_dir))
    eng_mod._BUSY_SEEN.update(state_dir=state_dir, automas_dir=automas)
    try:
        print("[1. _automas_busy() covers ScriptConfig even when runtime-snapshot omits it]")
        applog.write_text(open_line, encoding="utf-8")
        eng_mod._automas_snapshot = lambda: {"tasks": []}
        check("snapshot omits ScriptConfig, app.log has open ScriptConfig -> _automas_busy() True",
              eng_mod._automas_busy(now=now), True)
        check("script_config_open() True while open", eng_mod.script_config_open(automas, now=now), True)
        print("\n[2. Master-config writes refuse to race an open ScriptConfig session]")
        write_master()
        before_raw = _master_file(automas).read_text(encoding="utf-8")
        ok_m, msg_m = commands._set_master({"game": "MaaEnd", "path": "ProtocolSpace/@enabled", "value": False})
        check("_set_master refused during ScriptConfig", (ok_m, "设置脚本" in msg_m), (False, True))
        ok_p, msg_p = sanity_plan.set_plan(automas, "Essence")
        check("sanity_plan.set_plan refused during ScriptConfig", (ok_p, "设置脚本" in msg_p), (False, True))
        check("master file untouched during ScriptConfig", _master_file(automas).read_text(encoding="utf-8"), before_raw)
        applog.write_text(open_line + close_line, encoding="utf-8")
        check("after ScriptConfig ends -> _automas_busy() False", eng_mod._automas_busy(now=now), False)
        check("script_config_open() False after end", eng_mod.script_config_open(automas, now=now), False)
        print("\n[3. Controller-cache desync (enabled=True, enabledByController=False) fixed by set_plan & write_maaend]")
        for label, write in (
                ("set_plan writes back synced enabledByController when enabled was already True",
                 lambda: sanity_plan.set_plan(automas, "OperatorProgression", "T-Creds")),
                ("write_maaend syncs stale enabledByController even when enabled was already True",
                 lambda: mastercfg.write_maaend(automas, None, "ProtocolSpace/@enabled", True))):
            write_master(ps_ctl=False)
            ok, _msg = write()
            check(label, (ok, *ps_flags()), (True, True, True))
    finally:
        eng_mod._BUSY_SEEN.clear()
        eng_mod._BUSY_SEEN.update(saved_seen)


def _set_scripts_offline(automas: Path):
    """commands' offline scripts.yaml path: no AUTO-MAS backend, no stage refusal."""
    from ark_relay.features import commands
    os.environ["ARK_AUTOMAS_DIR"] = str(automas)
    commands._backend_scripts = lambda: (None, "")
    commands._stage_refusal = lambda _s: ""
    return commands


def _bare_lf(b: bytes) -> int:
    return b.count(b"\n") - b.count(b"\r\n")


def _part_automas_v510_maa_users_schema():
    """#214: AUTO-MAS v5.10 scripts.yaml keeps MAA's accounts under `users`; every reader gets them and
    every write-back keeps the key and the file's CRLF."""
    import importlib.util

    from ark_relay.core import mastercfg, plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import annihilation, runwatch, snapshot, stagegate

    # Scrubbed from the machine's v5.10 scripts.yaml (2026-11-28): MAA uses `users`, MaaEnd / OK-WW `UserData`.
    SCRIPTS_V510 = """\
order:
- uid: 754d129e-d587-435b-b75f-a0b91aac7020
  type: MaaConfig
- uid: 59da8762-8fa7-4260-8aee-10f9ca00097a
  type: MaaEndConfig
- uid: c5e96ddc-aae9-4a73-b6fe-1312a417382d
  type: OkwwConfig
data:
  754d129e-d587-435b-b75f-a0b91aac7020:
    game:
      unavailable_reason: ''
      game_id: 51b140a7-5b6b-442f-8bed-78ea5d0ee4e6
      device_id: b15c3cc7-dfcb-5ddb-a937-db3cf05d4a93
    info: {}
    Info:
      Name: MAA
      Path: D:\\ark\\maa
    Run:
      IfAutoInstallGameApk: true
      IfCheckGameUpdate: true
    Update:
      TakeoverEnabled: true
      Channel: beta
    users:
      order:
      - uid: 12eaa794-6946-4b07-8d6c-22b01d8160bc
        type: MaaUserConfig
      data:
        12eaa794-6946-4b07-8d6c-22b01d8160bc:
          info:
            mode: 脚本
            if_quick_config: true
            proxy_status: ''
            last_result: ''
            plan_id: '-'
          Data:
            AnnihilationCompletedWeek: 2026-W48
            LastProxyDate: '2026-11-28T01:00:46.223205Z'
            StaminaPipelineBackup: '{"Stage": {"MedicineNumb": 999, "Stage": "YW-4", "StageMode": "Fixed"}}'
            StaminaPipelineVersion: 1
          Info:
            Base: shared
            IfQuickConfig: true
            Name: arknights
            Notes: 无
            RemainedDay: -1
            Server: Official
            Status: true
          Stage:
            MedicineNumb: 999
            SeriesNumb: '0'
            Stage: OS-4
            StageMode: Fixed
            Stage_1: '-'
            Stage_2: '-'
            Stage_3: '-'
          Task:
            ActivityMedicineNumb: 0
            ActivityStageIndex: 1
            Annihilation: Annihilation
            AnnihilationStartWeekday: Monday
            IfActivityFirst: false
            IfFight: true
            InfrastMode: Normal
          custom_webhooks:
            order: []
            data: {}
          Notify_CustomWebhooks:
            order: []
            data: {}
  59da8762-8fa7-4260-8aee-10f9ca00097a:
    Game:
      LaunchMode: MaaEnd
      CloseOnFinish: true
      ControllerType: Win32-Front
      LauncherPath: null
      Path: D:\\endfield\\Endfield.exe
      RestoreDisplayType: Fullscreen
      RestoreResolution: 1920x1080
      SetResolution: true
      WaitTime: 60
    Info:
      Name: MaaEnd
      Path: D:\\ark\\maaend
    Update:
      TakeoverEnabled: true
      Channel: beta
    UserData:
      order:
      - uid: cb329eaf-c4c0-4e12-9dd4-961e5b2cc7f1
        type: MaaEndUserConfig
      data:
        cb329eaf-c4c0-4e12-9dd4-961e5b2cc7f1:
          Info:
            Name: endfield
            RemainedDay: -1
            Status: true
          Task:
            AutoEssenceSpecifiedLocation: VFTheHub
            IfAutoEssence: true
            IfAutoUseSpMedication: true
            IfProtocolSpace: false
            SanityTaskType: OperatorProgression
  c5e96ddc-aae9-4a73-b6fe-1312a417382d:
    Game:
      Enabled: true
      IfAutoUpdate: true
      Path: D:\\Wuthering Waves\\launcher.exe
    Info:
      Name: OK-WW
      RootPath: D:\\ark\\okww
    UserData:
      order:
      - uid: 50ca12aa-0288-4592-982e-60f0bd6dc74e
        type: OkwwUserConfig
      data:
        50ca12aa-0288-4592-982e-60f0bd6dc74e:
          Info:
            IfQuickConfig: false
            Name: wuwa
            RemainedDay: -1
            Status: true
          Task:
            AdditionalTasks: []
            FarmNightmareNestForDailyEcho: true
            MaterialSelection: Shell Credit
            WhichForgeryChallengeToFarm: 1
            WhichTacetSuppressionToFarm: 1
            WhichToFarm: Simulation Challenge
"""
    QUEUES_V510 = """\
order:
- uid: q-evening
  type: QueueConfig
data:
  q-evening:
    Info:
      AfterAccomplish: NoAction
      CycleEnabled: false
      Name: 晚班
      StartUpMode: Never
      TimeEnabled: true
    TimeSet:
      order:
      - uid: ts-1
        type: TimeSet
      data:
        ts-1:
          Info:
            Days: [Monday, Tuesday, Wednesday, Thursday, Friday, Saturday, Sunday]
            Enabled: true
            Time: '2000-01-01T13:30:00Z'
    QueueItem:
      order:
      - uid: qi-1
        type: QueueItem
      data:
        qi-1:
          Info:
            ScriptId: 754d129e-d587-435b-b75f-a0b91aac7020
          Schedule:
            Days: [Monday, Tuesday, Wednesday, Thursday, Friday, Saturday, Sunday]
"""
    PLANS_V510 = """\
order:
- uid: p-1
  type: MaaPlanConfig
data:
  p-1:
    Info:
      Mode: ALL
      Name: 新 MAA 计划表
    ALL:
      MedicineNumb: 0
      Stage: '-'
      Stage_1: '-'
      Stage_2: '-'
      Stage_3: '-'
"""
    MAA, USER, MAAEND = ("754d129e-d587-435b-b75f-a0b91aac7020", "12eaa794-6946-4b07-8d6c-22b01d8160bc",
                         "59da8762-8fa7-4260-8aee-10f9ca00097a")
    root = tmpdir()
    cfg = root / "config"
    cfg.mkdir(parents=True)
    for name, text in (("scripts.yaml", SCRIPTS_V510), ("queues.yaml", QUEUES_V510), ("plans.yaml", PLANS_V510)):
        (cfg / name).write_text(text, encoding="utf-8")
    # The MAA gui.new.json master beside it, and a MAA resource folder for stagegate to check OS-4.
    maa_cfg = _cfg_dir(root, MAA)
    maa_cfg.mkdir(parents=True)
    (maa_cfg / "gui.new.json").write_text(json.dumps({"Current": "Default", "Configurations": {"Default": {"TaskQueue": [
        {"TaskType": "Infrast", "Name": "基建换班", "UsesOfDrones": "Money"},
        {"TaskType": "Award", "Name": "领取奖励", "Award": True, "Mail": True, "FreeGacha": False}]}}},
        ensure_ascii=False), encoding="utf-8")
    maa_dir = root / "maa"
    (maa_dir / "resource" / "tasks").mkdir(parents=True)
    (maa_dir / "resource" / "tasks" / "activities.json").write_text(json.dumps({"OS-4": {"next": []}}), encoding="utf-8")

    def maa_user(path: Path) -> dict:
        doc = mastercfg.read(path)
        entry, node = next((e, n) for e, n in mastercfg.iter_nodes(doc) if e.get("uid") == MAA)
        return mastercfg.script_users(entry, node)[USER]

    def maa_block(text):
        return text.split(f"{MAAEND}:")[0]
    print("[1. mastercfg.read / check / read_maa 对 v5.10 users 节点全数读通]")
    doc = mastercfg.read(cfg / "scripts.yaml")
    maa_entry, maa_node = next((e, n) for e, n in mastercfg.iter_nodes(doc) if e.get("uid") == MAA)
    check("scripts.yaml 的 MaaConfig 通过 script_users 读出 users 且无重复 UserData 键",
          (USER in mastercfg.script_users(maa_entry, maa_node), "UserData" not in maa_node), (True, True))
    res = mastercfg.check(root, version="v5.10.0")
    check("mastercfg.check 全部契约项通过（含 MAA user）", (res.missing, res.unreadable, res.judged >= 40), ([], [], True))
    rm = mastercfg.read_maa(root)
    check("mastercfg.read_maa 正常读出无人机与领奖母本",
          (rm["values"].get(mastercfg.MAA_DRONES_PATH), rm["values"].get("Award/Award")), ("Money", True))
    print("[2. plan / annihilation / runwatch / stagegate / snapshot 全仓调用方准确读取 OS-4 与剿灭]")
    ms = plan._scripts(cfg)[MAA]
    check("plan._scripts 读出 MAA Stage/StageMode/MedicineNumb/Annihilation/IfFight",
          (ms.get("fight"), ms.get("stage_mode"), (ms.get("stage_info") or {}).get("Stage"),
           (ms.get("stage_info") or {}).get("MedicineNumb"), ms.get("annihilation")), (True, "Fixed", "OS-4", 999, "Annihilation"))
    plan._last_error.clear()
    plan._annihilation_done_tomorrow = lambda _d: False
    plan.maintenance_lines = lambda _d: []
    plan._asar_value_labels = lambda _a, _s: {"Annihilation": "当前委托"}
    with _caught(plan.log, logging.WARNING) as pw:
        text = plan.next_plan(root)
    check("plan.next_plan 输出明日方舟 OS-4 与剿灭安排且 0 报警", ("OS-4" in text, "剿灭 当前委托" in text, pw.msgs()),
          (True, True, []))
    users_list = list(annihilation._maa_users(doc))
    check("annihilation._maa_users 读出 MAA 账号与 Annihilation",
          (len(users_list), mastercfg.get(users_list[0], "Annihilation"),
           (users_list[0].get("Data") or {}).get("AnnihilationCompletedWeek")), (1, "Annihilation", "2026-W48"))
    check("runwatch._script_of 读出 MAA 种类与用户名", runwatch._script_of(root, MAA), ("MAA", "arknights"))
    verdict, stg, why = stagegate.run_verdict(root, maa_dir, datetime(2026, 11, 29, 9, 0, tzinfo=SERVER_TZ),
                                              mas_get=lambda _p, _b=None: (_ for _ in ()).throw(ConnectionRefusedError()))
    check("stagegate.run_verdict 读出 OS-4 且不是「MAA 没有用户」", (verdict, stg, "没有用户" in why), (stagegate.YES, "OS-4", False))
    snap = snapshot.maa_from_files(root)
    check("snapshot.maa_from_files 准确读出 OS-4 / Fixed / 999 / Annihilation / IfFight=True",
          tuple(snap.get(k) for k in ("关卡", "关卡模式", "理智药", "剿灭", "作战开关")), ("OS-4", "Fixed", 999, "Annihilation", True))
    print("[3. 写回安全：离线改 Stage / MedicineNumb 与 patch_yaml_text 严守原 users 键名且不误改备份串]")
    commands = _set_scripts_offline(root)
    ok_s, msg_s = commands._set_stage("1-7")
    check("离线 _set_stage 成功", (ok_s, "OS-4" in msg_s and "1-7" in msg_s), (True, True))
    ok_m, msg_m = commands._set_medicine(5)
    check("离线 _set_medicine 成功", (ok_m, "999" in msg_m and "5" in msg_m), (True, True))
    raw_after = (cfg / "scripts.yaml").read_text(encoding="utf-8")
    check("回写后 MAA 节点严格保留原键名 users:（绝不写成 UserData:）",
          ("\n    users:\n" in maa_block(raw_after), "\n    UserData:\n" in maa_block(raw_after)), (True, False))
    u = maa_user(cfg / "scripts.yaml")
    check("回读 Stage=1-7、MedicineNumb=5 且 StaminaPipelineBackup 原样未动",
          (u["Stage"]["Stage"], u["Stage"]["MedicineNumb"], '"Stage": "YW-4"' in u["Data"]["StaminaPipelineBackup"],
           '"MedicineNumb": 999' in u["Data"]["StaminaPipelineBackup"]), ("1-7", 5, True, True))
    # scripts/windows/fix_maaend_preupdate.py runs on the same file on the game machine.
    spec = importlib.util.spec_from_file_location(
        "fix_maaend_preupdate_v510", Path(__file__).resolve().parents[2] / "scripts" / "windows" / "fix_maaend_preupdate.py")
    fmp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fmp)
    OFF = ("      TakeoverEnabled: true\n      Channel: beta\n    UserData:",
           "      TakeoverEnabled: false\n      Channel: stable\n    UserData:")
    patched = fmp.patch_yaml_text(raw_after.replace(*OFF))
    check("fix_maaend_preupdate.patch_yaml_text 修 MaaEnd 后仍保留 MAA 原键 users:",
          ("\n    users:\n" in maa_block(patched), "\n    UserData:\n" in maa_block(patched), fmp.inspect_yaml_text(patched)["ok"]),
          (True, False, True))
    print("[4. CRLF 实文件落盘保真（_set_stage/_set_medicine/_set_wait_time/apply_yaml_file）]")
    crlf_root = tmpdir()
    (crlf_root / "config").mkdir(parents=True)
    # A trailing-space Stage: group head, the nested backup JSON and MaaEnd's update not taken over, all CRLF.
    crlf_src = SCRIPTS_V510.replace("          Stage:\n", "          Stage:   \n", 1).replace(*OFF, 1).replace("\n", "\r\n")
    crlf_yaml = crlf_root / "config" / "scripts.yaml"
    crlf_yaml.write_bytes(crlf_src.encode("utf-8"))
    n_crlf = crlf_src.count("\r\n")
    check("CRLF 样本初始全为 CRLF 且无裸 LF", (n_crlf > 50, _bare_lf(crlf_yaml.read_bytes())), (True, 0))
    commands = _set_scripts_offline(crlf_root)
    for label, call, word in (("_set_stage", lambda: commands._set_stage("CE-6"), "CE-6"),
                              ("_set_medicine", lambda: commands._set_medicine(12), "12"),
                              ("_set_wait_time", lambda: commands._set_wait_time(120), "120")):
        ok, msg = call()
        b = crlf_yaml.read_bytes()
        check(f"CRLF 离线 {label} 成功且全盘保留 CRLF（bare_lf=0）", (ok, word in msg, b.count(b"\r\n"), _bare_lf(b)),
              (True, True, n_crlf, 0))
    cu = maa_user(crlf_yaml)
    check("CRLF 回写后数值准确且 StaminaPipelineBackup 纹丝不动、users 键名保留",
          (cu["Stage"]["Stage"], cu["Stage"]["MedicineNumb"], mastercfg.read(crlf_yaml)["data"][MAAEND]["Game"]["WaitTime"],
           '"Stage": "YW-4"' in cu["Data"]["StaminaPipelineBackup"], b"\r\n    users:\r\n" in b.split(f"{MAAEND}:".encode())[0]),
          ("CE-6", 12, 120, True, True))
    hl_file = crlf_root / "state" / "HARDLOCK.json"
    hl_file.parent.mkdir(parents=True)
    applied = fmp.apply_yaml_file(crlf_yaml, hardlock_file=hl_file)
    b = crlf_yaml.read_bytes()
    check("fix_maaend_preupdate.apply_yaml_file 落盘保留全部 CRLF 且修通 Update",
          (applied["changed"], applied["ok"], b.count(b"\r\n"), _bare_lf(b), b"\r\n    users:\r\n" in b.split(f"{MAAEND}:".encode())[0]),
          (True, True, n_crlf, 0, True))
    print("[5. 账号集合按脚本类型取（MaaConfig → users，MaaEnd / OK-WW → UserData），不猜]")

    def coll(uid, kind, name):
        return {"order": [{"uid": uid, "type": kind}], "data": {uid: {"Info": {"Name": name}}}}

    typed = {"order": [{"uid": "m", "type": "MaaConfig"}, {"uid": "e", "type": "MaaEndConfig"}, {"uid": "o", "type": "OkwwConfig"}],
             "data": {"m": {"Info": {"Name": "MAA"}, "UserData": coll("u-stale", "MaaUserConfig", "ark-stale"),
                            "users": coll("u-active", "MaaUserConfig", "ark-real")},
                      "e": {"Info": {"Name": "MaaEnd"}, "UserData": coll("u-end", "MaaEndUserConfig", "endfield")},
                      "o": {"Info": {"Name": "OK-WW"}, "users": coll("u-ww", "OkwwUserConfig", "wuwa")}}}
    mastercfg._users_key_said.clear()
    with _caught(mastercfg.log) as said:
        got_users = {str(e["uid"]): sorted(mastercfg.script_users(e, n)) for e, n in mastercfg.iter_nodes(typed)}
        for e, n in mastercfg.iter_nodes(typed):      # a second pass must not repeat the warning
            mastercfg.script_users(e, n)
    check("MaaConfig：读 users，旁边的旧 UserData 不读", got_users["m"], ["u-active"])
    check("MaaEndConfig：读 UserData", got_users["e"], ["u-end"])
    check("OkwwConfig：不在 UserData 下就读不到，不去 users 里猜", got_users["o"], [])
    # The group line is plain words: which type and key go to the DEBUG line only.
    check("读不到的说一次（一条进群的 WARNING），不是每读一次说一次", said.msgs(logging.WARNING),
          ["调度程序的脚本账号结构变了，中继读不到它的账号"])
    print("[6. info_view 接线闭环：仅含小写 info 的账号在 plan / runwatch / snapshot 全链生效]")
    low_root = tmpdir()
    (low_root / "config").mkdir(parents=True)
    (low_root / "config" / "scripts.yaml").write_text("""\
order:
- uid: okww-low-1
  type: OkwwConfig
data:
  okww-low-1:
    Info:
      Name: OK-WW
      RootPath: D:\\ark\\okww
    UserData:
      order:
      - uid: u-low-1
        type: OkwwUserConfig
      data:
        u-low-1:
          info:
            name: wuwa-lower
            enabled: true
            if_quick_config: true
          Task:
            WhichToFarm: Forgery Challenge
            WhichForgeryChallengeToFarm: 2
""", encoding="utf-8")
    check("plan._okww_quick_overrides 经 info_view 读出小写 info.if_quick_config", plan._okww_quick_overrides(low_root),
          {"Which to Farm": "Forgery Challenge", "Which Forgery Challenge to Farm": 2})
    check("runwatch._script_of 经 info_view 读出小写 info.name", runwatch._script_of(low_root, "okww-low-1"),
          ("OK-WW", "wuwa-lower"))
    lower = lambda name, task: {"info": {"name": name, "enabled": True, "if_quick_config": True}, "Task": task}  # noqa: E731
    answers = {"/api/scripts/get": {"s-end": {"Info": {"Name": "MaaEnd"}}, "s-okww": {"Info": {"Name": "OK-WW"}}},
               ("/api/scripts/user/get", "s-end"): {"u1": lower("ef-low", {"SanityTaskType": "AutoEssence", "IfAutoEssence": True})},
               ("/api/scripts/user/get", "s-okww"): {"u2": lower("ww-low", {"WhichToFarm": "Simulation Challenge"})}}
    snapshot._post = lambda path, body=None, timeout=5: {"data": answers.get(path) or answers.get(
        (path, (body or {}).get("scriptId"))) or {}}
    snap_out: dict = {}
    snapshot._mas(snap_out)
    check("snapshot._mas 经 info_view 识别 MaaEnd 与 OK-WW 小写 info.if_quick_config=True",
          (snap_out.get("MaaEnd", {}).get("这些设置生效吗"), snap_out.get("OK-WW(MAS侧)", {}).get("这些设置生效吗")), ("生效", "生效"))


def _part_c2_ruamel_yaml_roundtrip():
    """commands.py rewrites the machine's v5.10 CRLF scripts.yaml losslessly: one changed line per write."""
    from ark_relay.core import mastercfg

    # Comments (top and inline), null, single quotes, the `users:` key, a Stage group head with a scalar Stage,
    # and a backup JSON string that also names "Stage" / "MedicineNumb" / "WaitTime".
    V510 = ("# AUTO-MAS v5.10 scripts config (preserve comment)\r\norder:\r\n- uid: maa-1\r\n  type: MaaConfig\r\n"
            "- uid: end-1\r\n  type: MaaEndConfig\r\ndata:\r\n  maa-1:\r\n    Info:\r\n      Name: MAA\r\n"
            "      Path: D:\\ark\\maa\r\n    users:\r\n      order:\r\n      - uid: u-maa\r\n        type: MaaUserConfig\r\n"
            "      data:\r\n        u-maa:\r\n          Info:\r\n            Name: arknights\r\n            Status: true\r\n"
            "          Stage:\r\n            Stage: 1-7  # 当前刷取关卡\r\n            StageMode: Fixed\r\n"
            "            MedicineNumb: 0\r\n          Data:\r\n"
            '            StaminaPipelineBackup: \'{"Stage":"OF-1","MedicineNumb":99,"WaitTime":90}\'\r\n'
            "  end-1:\r\n    Info:\r\n      Name: MaaEnd\r\n    Game:\r\n      LauncherPath: null\r\n      WaitTime: 120\r\n")
    root = tmpdir("c2-ruamel-")
    (root / "config").mkdir()
    sp = root / "config" / "scripts.yaml"
    sp.write_bytes(V510.encode("utf-8"))
    commands = _set_scripts_offline(root)

    def line_diffs(before_s: str, after_s: str) -> list[tuple[int, str, str]]:
        a, b = before_s.splitlines(keepends=True), after_s.splitlines(keepends=True)
        return [(i + 1, x, y) for i, (x, y) in enumerate(zip(a, b, strict=True)) if x != y]

    def one_line(call, old, new, also=()):
        """`call` changes exactly the line `old` into `new`, keeps CRLF, and the `also` texts survive."""
        before = sp.read_bytes().decode("utf-8")
        ok, _msg = call()
        after = sp.read_bytes().decode("utf-8")
        d = line_diffs(before, after)
        return ((ok, len(d), d[0][1].strip() if d else "", d[0][2].strip() if d else "", _bare_lf(after.encode()),
                 *(t in after for t in also)), (True, 1, old, new, 0, *(True for _ in also)), after)

    got, want, a1 = one_line(lambda: commands._set_stage("TO-5"), "Stage: 1-7  # 当前刷取关卡", "Stage: TO-5  # 当前刷取关卡")
    check("_set_stage 成功且精准单行 diff（保留行内注释与原多空格间距）", got, want)
    check("注释、users: 键名、LauncherPath: null 与 StaminaPipelineBackup 嵌套 JSON 完整无损",
          tuple(t in a1 for t in ("# AUTO-MAS v5.10 scripts config (preserve comment)\r\n", "    users:\r\n",
                                  "      LauncherPath: null\r\n",
                                  'StaminaPipelineBackup: \'{"Stage":"OF-1","MedicineNumb":99,"WaitTime":90}\'\r\n')),
          (True, True, True, True))
    got, want, _a = one_line(lambda: commands._set_medicine(3), "MedicineNumb: 0", "MedicineNumb: 3", ('"MedicineNumb":99',))
    check("_set_medicine 成功且精准单行 diff（不误改备份 JSON 里 MedicineNumb:99）", got, want)
    got, want, a3 = one_line(lambda: commands._set_wait_time(180), "WaitTime: 120", "WaitTime: 180", ('"WaitTime":90',))
    check("_set_wait_time 成功且精准单行 diff（不误改备份 JSON 里 WaitTime:90）", got, want)

    dup = (a3.replace("- uid: end-1\r\n", "- uid: maa-2\r\n  type: MaaConfig\r\n- uid: end-1\r\n", 1)
           + "  maa-2:\r\n    Stage:\r\n      Stage: CE-6\r\n")
    sp.write_bytes(dup.encode("utf-8"))
    ok_dup, msg_dup = commands._set_stage("LS-6")
    check("存在两个 MaaConfig 时拒绝写盘且原文件不动",
          (ok_dup, "预期恰好 1 个" in msg_dup, sp.read_bytes().decode("utf-8") == dup), (False, True, True))

    # BOM kept; ~ / empty / null side by side; a 6-space list; a multi-space comment; CRLF: only Stage changes.
    mixed = ("\ufeff# 顶部注释\r\nusers:\r\n  甲:\r\n    Info:\r\n      Stage: \"1-7\"   # 关卡\r\n      Note: ~\r\n"
             "      Empty:\r\n      Tag: null\r\n    StaminaPipelineBackup: '{\"Stage\": \"CE-6\", \"x\": [1, 2]}'\r\n"
             "  乙:\r\n    Plan:\r\n      - a\r\n      - b\r\n")
    out = mastercfg.set_scalar(mixed, ("users", "甲", "Info", "Stage"), "TO-5")
    md = line_diffs(mixed, out)
    check("BOM + ~/空值/null 三种空写法 + 6 格列表缩进 + 多空格注释 + CRLF 全部无损，仅改 Stage 一行",
          (out.startswith("\ufeff"), len(md), md[0][2] if md else "", "      Note: ~\r\n" in out, "      Empty:\r\n" in out,
           "      Tag: null\r\n" in out, "      - a\r\n      - b\r\n" in out, "\n" not in out.replace("\r\n", "")),
          (True, 1, '      Stage: "TO-5"   # 关卡\r\n', True, True, True, True, True))
    sp.write_bytes(("\ufeff" + V510).encode("utf-8"))
    ok_bom, _m = commands._set_stage("CE-6")
    after_bom = sp.read_bytes().decode("utf-8")
    check("端到端 _set_stage 修改带 BOM 的 scripts.yaml 后 BOM 保留且精准单行 diff",
          (ok_bom, after_bom.startswith("\ufeff"), len(line_diffs("\ufeff" + V510, after_bom)), "Stage: CE-6" in after_bom),
          (True, True, 1, True))
    try:
        mastercfg.set_scalar("a:\n  Stage: 1-7\n  Stage: CE-6\n", ("a", "Stage"), "TO-5")
        dup_key_rejected = False
    except Exception:  # noqa: BLE001
        dup_key_rejected = True
    check("同一映射出现重复键直接拒改（不静默覆盖）", dup_key_rejected, True)
    for label, text, path, value, want in (
            ("裸 `-` 与流式空值 `{x: , y: ~}` 逐字节无损", "a:\n  Stage: 1\n  L:\n  -\n  O: {x: , y: ~}\n", ("a", "Stage"), "2",
             "a:\n  Stage: '2'\n  L:\n  -\n  O: {x: , y: ~}\n"),
            ("块标量 `Stage: |` 定点替换为单行，其余逐字节无损", "a:\n  Stage: |\n    1-7\n  L:\n  -\n  O: {x: , y: ~}\n",
             ("a", "Stage"), "TO-5", "a:\n  Stage: TO-5\n  L:\n  -\n  O: {x: , y: ~}\n"),
            ("折叠块标量 `Stage: >` 定点替换为单行，其余逐字节无损", "a:\n  Stage: >\n    1-7\n  L:\n  -\n  O: {x: , y: ~}\n",
             ("a", "Stage"), "TO-5", "a:\n  Stage: TO-5\n  L:\n  -\n  O: {x: , y: ~}\n"),
            ("流式映射 `{Stage: 1, x: }` 仅替换 Stage 值，保留空值 `x: `", "a:\n  O: {Stage: 1, x: }\n", ("a", "O", "Stage"), "2",
             "a:\n  O: {Stage: '2', x: }\n"),
            ("空标量 `Stage:` 定点写入，不伤后续行", "a:\n  Stage:\n  L:\n  -\n", ("a", "Stage"), "TO-5",
             "a:\n  Stage: TO-5\n  L:\n  -\n")):
        check(label, mastercfg.set_scalar(text, path, value), want)


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_mastercfg_main, _part_mastercfg_jsonc_strings, _part_mastercfg_protocolspace, _part_maaend_controller_cache,
        _part_maaend_defs_228, _part_maaend_migrate_options, _part_maaend_migrate_stock_switch,
        _part_maaend_migrate_unread_defs, _part_maaend_name_mismatch, _part_maaend_phone_page_beta5,
        _part_maaend_schedule_skip, _part_maaend_skipped_report, _part_maaend_write_readback, _part_maaend_watchdog_main,
        _part_maaend_no_d3d11_alarm, _part_maaend_essence_met, _part_maaend_essence_stamina_out,
        _part_maaend_full_at_anchor, _part_maaend_round_upper_bound, _part_maaend_sanity, _part_maaend_sanity_fit,
        _part_maaend_sanity_one_formula, _part_maaend_update_after_done, _part_maaend_update_record,
        _part_maaend_update_restart, _part_maaend_update_restart_never_final, _part_maaend_watchdog_onepush,
        _part_spmed_kept_off_push, _part_spmed_v232, _part_spmed_v233_rc1, _part_essence_filler_main,
        _part_essence_filler_pushes_state, _part_scriptconfig_race_and_protocolspace_guard,
        _part_automas_v510_maa_users_schema, _part_c2_ruamel_yaml_roundtrip]))
