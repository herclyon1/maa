"""仓内确定性铁律工程门禁（自动纳入 scripts/ci/relay-tests.sh）。

覆盖五大核心红线，且支持通过环境变量在隔离沙箱里做投毒突变验证：
- ARK_IRON_GATE_ROOT  ：覆写本次扫描与验证的仓库根目录（用于单仓投毒测试）
- ARK_IRON_GATE_REPOS ：覆写 G6 跨仓禁加密扫描目录（按 os.pathsep 分隔，缺路径直接报错）

门禁清单：
- G1 (D-1010 关机红线)：AST + 行为实测，严禁引入键鼠空闲检测（GetLastInputInfo/human_idle/user_idle/user32），
  验证排班跑完照常软关机，且系统事件 1075 取消时仅进群报一句。
- G2 (日报绝对白名单与禁压错红线)：AST 全量封禁 errwatch.recovered / RECOVERED / _note_recovered / _recovered 旁路
  与 texts.py 盲盒翻译；正向校验 report.py 白名单 Schema 硬拒绝非白名单区块；负向注入卡池崩/采集失败/补跑失败/
  关卡拦截/瞬态耗尽/账本失败未完未核 6 类异常，验证日报标题与正文 0 字节报错文案且报错通道 100% 收到推送；
  同步验证 notify.py 写盘异常 fail-closed 留机锁与 texts.py 结构化中文错因输出。
- G3-Boot (开机去海外依赖)：开机探网路径零海外 GitHub 探针，行为实测仅轮询国内 COS/官服域名。
- G4 (零硬编码最新版工具闸门)：全仓零 PowerShell 5.1 / 零 wmic / 零 /usr/bin/python3 / 零 PY314 / 零 Python314
  / 零静态版本 floor / 零裸 python3，并在 macOS 动态校验 called_ver == max_installed_ver。
- G5 (分层北京时间断电硬锁)：全 16 入口覆盖检查 + 7 个边界时刻（08:21/08:25/08:39/08:40/08:45/08:46/08:47）
  对公共库与真实代表入口的行为实测（第 1 层不误杀 08:25 只读探活，第 2 层严锁 08:22–08:46）。
- G6 (D213 私有工具禁加密)：跨 3 私有仓（maa-automation / ark-remote / transit-app）零 Keystore/Tink/AEAD/Fernet。
- G7 (Batch 3A 原生 winproc / 去 WMI COM / 零无超时 subprocess)：全仓生产代码零 WbemScripting/winmgmts/Win32_Process、
  断言 procwatch.ShutdownGuardWatch 与 EvtSubscribe 完好存在、全仓零缺 timeout= 的 subprocess 调用、
  全仓（含 scripts/mac/）零裸 tasklist/taskkill 调用（仅显式白名单豁免 echofarm._kill_on_desktop 的 Session 1 bat 文本）。
"""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast
import importlib.util
import json
import logging
import os
import re
import stat
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path
from unittest import mock

from _parts import check, mas_coll, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml

_REAL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REAL_ROOT / "relay"))

# B2 仓外演练脚本（仅在未用 ARK_IRON_GATE_ROOT 切向沙箱且文件存在时检查）
_B2_VERIFY = Path("/Users/herclyon/Money/styl-work/remote-ref/tools/verify.py")
_B2_REH = Path("/Users/herclyon/Money/styl-work/remote-ref/tools/relay_shift_rehearsal.py")


def _gate_root() -> Path:
    """返回本次门禁待检仓库根目录（优先读取沙箱覆写变量 ARK_IRON_GATE_ROOT）。"""
    override = os.environ.get("ARK_IRON_GATE_ROOT", "").strip()
    return Path(override).resolve() if override else _REAL_ROOT


def _use_relay(root: Path) -> None:
    """把待检仓的 relay/ 放到导入路径最前（沙箱根目录时导入的是沙箱里的 ark_relay）。"""
    relay_str = str(root / "relay")
    if relay_str not in sys.path:
        sys.path.insert(0, relay_str)


def _docstring_ids(tree: ast.AST) -> set[int]:
    """收集 AST 中所有文档字符串节点 id，避免说明文字误报。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body:
            first = body[0]
            if (isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                ids.add(id(first.value))
    return ids


_PARSED: dict[Path, tuple[ast.AST | None, set[int], str]] = {}


def _parse(path: Path) -> tuple[ast.AST | None, set[int], str]:
    """解析一个 .py（同一进程内 G1/G2/G7 共用一次解析）：返回 (AST 或 None, 文档字符串节点 id, 语法错误说明)。"""
    if path not in _PARSED:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        except SyntaxError as exc:
            _PARSED[path] = (None, set(), f"SyntaxError({exc})")
        else:
            _PARSED[path] = (tree, _docstring_ids(tree), "")
    return _PARSED[path]


def _iter_files(base: Path, skip_dirs, suffixes=None):
    """os.walk 遍历 base：剪掉 skip_dirs 与 .venv* 目录，逐目录按文件名排序产出后缀在 suffixes 内的文件。"""
    for cur_dir, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".venv")]
        for fn in sorted(files):
            p = Path(cur_dir) / fn
            if suffixes is None or p.suffix in suffixes:
                yield p


def _load_module_from(name: str, path: Path):
    """从指定路径动态加载 Python 模块，避免受 sys.modules 缓存干扰。"""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载模块：{path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _at(hh: int, mm: int) -> datetime:
    """2026-11-28 当天的北京时间时刻（关机 / 留机 / 日报实测共用的固定日期，不受真实钟点影响）。"""
    from ark_relay.core.config import SERVER_TZ
    return datetime(2026, 11, 28, hh, mm, tzinfo=SERVER_TZ)


def _evening_engine(tmp: Path, user: dict, run_id: str):
    """沙箱里排好 21:30 晚班 MAA、21:20 开机、21:31–22:05 跑完一趟的真实引擎，供 shutdown.decide 实测。"""
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import Notifier

    automas, state_dir, hist_dir = tmp / "AUTO-MAS", tmp / "state", tmp / "history"
    for d in (automas / "config", state_dir, hist_dir):
        d.mkdir(parents=True, exist_ok=True)
    write_mas_yaml(
        automas,
        queues=mas_coll([
            mas_queue(
                "q1",
                {"Name": "Evening-MAA", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                times=[("t1", {"Info": {"Enabled": True, "Time": "21:30"}})],
                items=[("i1", {"Info": {"ScriptId": "s1"}})],
            ),
        ]),
        scripts=mas_coll([
            mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": r"D:\MAA"}}, users=[("u1", user)]),
        ]),
    )
    os.environ.update(
        ARK_HISTORY_DIR=str(hist_dir), ARK_AUTOMAS_DIR=str(automas), ARK_STATE_DIR=str(state_dir),
        ARK_SHUTDOWN_AFTER_RUN="1", ARK_SHUTDOWN_MIN_UPTIME="600", SERVERCHAN_KEY="",
    )
    cfg = Config()
    e = eng_mod.Engine(cfg, source=None, state=State(cfg.state_dir), notifier=Notifier(cfg))
    e._scripts_running = lambda: False
    e.state.report_sent = lambda _d: True
    e._boot_time = lambda _now: _at(21, 20)
    e._handled_any = True
    e._started_at = _at(21, 20)
    (state_dir / "ledger-2026-11-28.jsonl").write_text(
        json.dumps({"script": "MAA", "started": _at(21, 31).isoformat(), "finished": _at(22, 5).isoformat(),
                    "ok": True, "run_id": run_id}) + "\n",
        encoding="utf-8",
    )
    return e


# ---------------------------------------------------------------------------
# G1: D-1010 关机红线（AST 严禁键鼠空闲检测 + 行为实测）
# ---------------------------------------------------------------------------

_G1_FORBIDDEN_IDLE_RE = re.compile(
    r"(?i)\b(GetLastInputInfo|LASTINPUTINFO|human_idle|user_idle|idle_seconds|check_idle|last_input_tick|get_idle_time)\b"
)


def _part_g1_d1010_shutdown():
    """G1：核验中继关机链路零键鼠空闲检测，并实测正常软关机与 1075 取消汇报行为。"""
    root = _gate_root()
    ark_dir = root / "relay" / "ark_relay"
    require("G1: relay/ark_relay 目录存在", ark_dir.is_dir(), str(ark_dir))

    # 1. 全量 AST 扫描 relay/ark_relay/ 严禁任何键鼠空闲检测符号或字符串，
    #    同时在 shutdown.py 内严禁调用 user32（仅允许 kernel32.GetTickCount64 读开机时长）。
    idle_hits: list[str] = []
    shutdown_user32_hits: list[str] = []
    for py_file in sorted(ark_dir.rglob("*.py")):
        rel = py_file.relative_to(root).as_posix()
        tree, doc_ids, err = _parse(py_file)
        if tree is None:
            idle_hits.append(f"{rel}: {err}")
            continue
        is_shutdown = py_file.name == "shutdown.py"
        for node in ast.walk(tree):
            tokens: list[tuple[int, str]] = []
            if isinstance(node, ast.Name):
                tokens.append((getattr(node, "lineno", 0), node.id))
            elif isinstance(node, ast.Attribute):
                tokens.append((getattr(node, "lineno", 0), node.attr))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                tokens.append((node.lineno, node.name))
            elif isinstance(node, ast.arg):
                tokens.append((getattr(node, "lineno", 0), node.arg))
            elif isinstance(node, ast.alias):
                tokens.append((getattr(node, "lineno", 0), node.name))
                if node.asname:
                    tokens.append((getattr(node, "lineno", 0), node.asname))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
                tokens.append((getattr(node, "lineno", 0), node.value))
            for ln, text in tokens:
                if _G1_FORBIDDEN_IDLE_RE.search(text):
                    idle_hits.append(f"{rel}:{ln}: {text[:80]}")
                if is_shutdown and re.search(r"(?i)\buser32\b", text):
                    shutdown_user32_hits.append(f"{rel}:{ln}: {text[:80]}")

    check("G1 AST: relay/ark_relay 零键鼠空闲检测符号", idle_hits, [])
    check("G1 AST: shutdown.py 零 user32 调用", shutdown_user32_hits, [])

    # 2. 行为实测：使用沙箱目录构造排班跑完的场景，验证 shutdown.decide 无条件判定 go，
    #    以及 1075 取消关机时仅生成一句简洁群通知（不含“去群里发消息取消关机”误导文案）。
    _use_relay(root)
    from ark_relay.features import shutdown as sd

    e = _evening_engine(tmpdir("iron-g1-"), {"Info": {"Name": "arknights"}, "Stage": {"Stage": "1-7"}, "Task": {}},
                        "g1-ok")
    verdict = sd.decide(e, _at(22, 15))
    check("G1 行为: 晚班跑完无条件放行软关机 go", (verdict.go, verdict.code), (True, "go"))

    # 核验事件 1075 取消关机：仅报一句、非 go、不含错误指引
    cancel_v = sd._cancel_verdict(_at(22, 15), _at(22, 16))
    check("G1 行为: 1075 取消判定为 cancelled", (cancel_v.go, cancel_v.code), (False, "cancelled"))
    check("G1 行为: 1075 群报文案简洁且无误导",
          cancel_v.say.startswith("关机被取消") and ("\n" not in cancel_v.say) and ("发消息" not in cancel_v.say),
          True)


# ---------------------------------------------------------------------------
# G2: 日报绝对白名单 + 全仓禁压错（清零 recovered / _recovered）+ 去盲盒 + 留机锁加固
# ---------------------------------------------------------------------------

_G2_FORBIDDEN_DAILY_WORDS = (
    "失败", "没读到", "读不到", "读不懂", "没贴上", "没干完", "没跑成", "没证据",
    "没走通", "没能开跑", "还是没成", "自己好了", "只进日报", "写进日报", "扣下",
    "未能读取", "没按你的设置跑", "重试", "不算失败", "报错", "异常", "待核",
    "❌", "⚠️", "↪️", "↻",
)
_G2_BLIND_BOX_TOKENS = (
    "这种报错中继还不认识",
    "原话有术语没翻译",
    "原话有术语",
    "自己好了，只进日报",
    "不进群，只进日报",
    "只进日报",
    "写进日报",
)
# AST 命中类别 -> 门禁标签（按此顺序逐项断言零命中）
_G2_AST_CHECKS = {
    "recovered_call": "G2 AST: 全 relay/ 零 errwatch.recovered 调用",
    "ark_recovered_const": "G2 AST: 全 relay/ 零 ark_recovered 常量",
    "note_recovered": "G2 AST: 全 relay/ 零 _note_recovered 符号",
    "eng_recovered": "G2 AST: 全 relay/ 零 eng._recovered 旁路",
    "errwatch_symbols": "G2 AST: errwatch.py 零 RECOVERED/recovered 定义",
    "blind_box_texts": "G2 AST: 全 relay/ 零盲盒与只进日报/写进日报文案",
}


def _g2_bad_words(text: str) -> list[str]:
    """日报文本里出现的违禁报错词（应为空）。"""
    return [w for w in _G2_FORBIDDEN_DAILY_WORDS if w in text]


def _g2_ast_scan(root: Path) -> dict[str, list[str]]:
    """全仓 AST 扫描 relay/（不含 tests/，并同步纳入 okww_files/parts/*.py.txt 覆盖层），
    统一封禁 errwatch.recovered / RECOVERED / _note_recovered / _recovered 与全仓盲盒/只进日报/写进日报文案。
    """
    hits: dict[str, list[str]] = {k: [] for k in _G2_AST_CHECKS}
    for py_file in _iter_files(root / "relay", {"tests", "fixtures", "__pycache__", "okww_files"}, {".py"}):
        rel = py_file.relative_to(root).as_posix()
        tree, doc_ids, err = _parse(py_file)
        if tree is None:
            hits["recovered_call"].append(f"{rel}: {err}")
            continue
        _g2_walk_ast(rel, tree, doc_ids, py_file.name == "errwatch.py", hits)
    parts_dir = root / "relay" / "ark_relay" / "features" / "okww_files" / "parts"
    if parts_dir.is_dir():
        for txt_file in sorted(parts_dir.glob("*.py.txt")):
            rel = txt_file.relative_to(root).as_posix()
            tree, doc_ids, err = _parse(txt_file)
            if tree is None:
                hits["recovered_call"].append(f"{rel}: {err}")
                continue
            _g2_walk_ast(rel, tree, doc_ids, False, hits)
    return hits


def _g2_walk_ast(rel: str, tree: ast.AST, doc_ids: set[int], is_errwatch: bool,
                 hits: dict[str, list[str]]) -> None:
    """检查单个 Python 文件的 AST 节点是否残留违禁压错或盲盒/只进日报文案（全仓统一拦截，无文件白名单盲区）。"""
    for node in ast.walk(tree):
        ln = getattr(node, "lineno", 0)
        if isinstance(node, ast.Attribute):
            if node.attr == "recovered":
                hits["recovered_call"].append(f"{rel}:{ln}: .{node.attr}")
            elif node.attr == "_note_recovered":
                hits["note_recovered"].append(f"{rel}:{ln}: .{node.attr}")
            elif node.attr == "_recovered":
                hits["eng_recovered"].append(f"{rel}:{ln}: .{node.attr}")
            elif node.attr == "RECOVERED":
                hits["errwatch_symbols"].append(f"{rel}:{ln}: .{node.attr}")
        elif isinstance(node, ast.Name):
            if node.id == "_note_recovered":
                hits["note_recovered"].append(f"{rel}:{ln}: {node.id}")
            elif node.id == "_recovered":
                hits["eng_recovered"].append(f"{rel}:{ln}: {node.id}")
            elif is_errwatch and node.id in ("RECOVERED", "recovered"):
                hits["errwatch_symbols"].append(f"{rel}:{ln}: {node.id}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "_note_recovered":
                hits["note_recovered"].append(f"{rel}:{ln}: def {node.name}")
            elif is_errwatch and node.name == "recovered":
                hits["errwatch_symbols"].append(f"{rel}:{ln}: def {node.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            if "ark_recovered" in node.value:
                hits["ark_recovered_const"].append(f"{rel}:{ln}: {node.value[:60]}")
            if any(tok in node.value for tok in _G2_BLIND_BOX_TOKENS):
                hits["blind_box_texts"].append(f"{rel}:{ln}: {node.value[:60]}")


def _g2_make_broken_automas(base: Path) -> Path:
    """在临时目录构造缺配置/未贴补丁/坏 JSON 的真实 AUTO-MAS 目录，用于无 mock 实测 plan.next_plan()。"""
    automas = base / "bad_automas"
    cfg = automas / "config"
    cfg.mkdir(parents=True)
    # 排班：早班 09:00 包含 MAA1(缺计划表+剿灭读不到)、MAA2(缺关卡设置)、MaaEnd(未知页签)、OK-WW(坏 FarmEchoTask + 巢穴未贴补丁)
    write_mas_yaml(
        automas,
        queues=mas_coll([
            mas_queue(
                "q1",
                {"Name": "Morning", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                times=[("t1", {"Info": {"Enabled": True, "Time": "09:00"}})],
                items=[
                    ("i1", {"Info": {"ScriptId": "s_maa1"}}),
                    ("i2", {"Info": {"ScriptId": "s_maa2"}}),
                    ("i3", {"Info": {"ScriptId": "s_end"}}),
                    ("i4", {"Info": {"ScriptId": "s_ww"}}),
                ],
            ),
        ]),
        scripts=mas_coll([
            mas_script("s_maa1", "MaaConfig", {"Info": {"Name": "MAA-1", "Path": r"D:\ark\maa"}}, users=[
                ("u1", {
                    "Info": {"Name": "u1"}, "Stage": {"StageMode": "missing_plan_uid"},
                    "Task": {"IfFight": True, "Annihilation": "Annihilation"},
                }),
            ]),
            mas_script("s_maa2", "MaaConfig", {"Info": {"Name": "MAA-2", "Path": r"D:\ark\maa"}}, users=[
                ("u2", {"Info": {"Name": "u2"}, "Task": {}}),
            ]),
            mas_script("s_end", "MaaEndConfig", {"Info": {"Name": "MaaEnd", "Path": r"D:\ark\maaend"}}, users=[
                ("u3", {"Info": {"Name": "u3"}, "Task": {}}),
            ]),
            mas_script("s_ww", "OkwwConfig", {"Info": {"Name": "OK-WW", "RootPath": r"D:\ark\okww"}}, users=[
                ("u4", {"Info": {"Name": "u4"}, "Task": {}}),
            ]),
        ]),
        plans=mas_coll([]),
    )
    # OK-WW 母本：正常体力刷模拟领域 + 坏 FarmEchoTask.json + 指定巢穴但补丁未贴上
    ww_d = automas / "data" / "s_ww" / "Default" / "ConfigFile"
    ww_d.mkdir(parents=True)
    (ww_d / "DailyTask.json").write_text(json.dumps({
        "Which to Farm": "Simulation Challenge",
        "Material Selection": "Shell Credit",
        "Additional Tasks to Run After Daily Task": [
            "Auto Farm all Nightmare Nest",
            "Teleport and Farm 4C Echo",
        ],
    }, ensure_ascii=False), encoding="utf-8")
    (ww_d / "NightmareNestTask.json").write_text(json.dumps({
        "Only Farm These Nests": "梦枢天罗、落渊南丘",
    }, ensure_ascii=False), encoding="utf-8")
    (ww_d / "FarmEchoTask.json").write_text("{broken json", encoding="utf-8")
    # MaaEnd 母本：未知 ProtocolSpace 页签
    end_d = automas / "data" / "s_end" / "Default" / "ConfigFile"
    end_d.mkdir(parents=True)
    (end_d / "mxu-MaaEnd.json").write_text(json.dumps({
        "instances": [{
            "id": "automas",
            "tasks": [{
                "taskName": "ProtocolSpace",
                "enabled": True,
                "optionValues": {"ProtocolSpaceTab": {"caseName": "UnknownTabV9"}},
            }],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    return automas


def _g2_write_collect_retry(sd: Path, day: str, doc: dict) -> None:
    """写当日 collect-retry 记录（采集补跑结果）。"""
    (sd / "collect-retry").mkdir()
    (sd / "collect-retry" / f"{day}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def _g2_fake_banners(collect):
    """report.banners 的替身：卡池只走给定的 collect，其余（读图/渲染/留痕/历史）一律空。"""
    return types.SimpleNamespace(
        collect=collect, image_reader=lambda _sd: None, render=lambda *a, **k: "",
        Trace=types.SimpleNamespace(new=lambda: None), save_trace=lambda *a, **k: None,
        update_history=lambda *a, **k: [],
    )


def _g2_report_eng(sd: Path, automas_dir: Path | None = None):
    """report._compose_daily 用到的最小引擎：真实 State，其余配置留空。"""
    from ark_relay.core.ledger import State
    return types.SimpleNamespace(
        cfg=types.SimpleNamespace(automas_dir=automas_dir, history_dir=None, maaend_dir=None,
                                  skland_token="", state_dir=sd),
        state=State(sd),
        _announce_banners=lambda *a, **k: None,
    )


def _g2_schema_and_negative_behavior() -> None:
    """G2 正向白名单 Schema 校验 + 真实无 mock plan.next_plan() 坏配置 + 多类异常注入。"""
    from ark_relay.core import notify, plan as plan_mod
    from ark_relay.features import (
        annihilation, banners, errwatch, maintenance, makeup, okww_overlay, report, stagegate,
    )

    # 1. 正向白名单 Schema 门禁：注册表非空，合法区块放行，非白名单区块硬抛出 ValueError
    check("G2 Schema: DAILY_WHITELIST_SECTIONS 非空", len(report.DAILY_WHITELIST_SECTIONS) >= 5, True)
    ok_title, ok_render = report.render_daily_whitelisted("📋 11-28 · 全绿 ✅", [
        ("runs", "✅ 明日方舟　09:00→09:10　10m　东京 10:00→10:10"),
        ("tomorrow_plan", "明天 09:00 自动执行"),
    ])
    check("G2 Schema: 白名单区块正常渲染",
          ("全绿 ✅" in ok_title and "✅ 明日方舟" in ok_render and "明天 09:00" in ok_render), True)
    bad_keys = ["errors", "self_heal", "makeup_failed", "collect_retry", "stagegate"]
    rejected: list[str] = []
    for bad_key in bad_keys:
        try:
            report.render_daily_whitelisted("📋 11-28 · 今日日报", [(bad_key, "异常内容")])
        except ValueError:
            rejected.append(bad_key)
    check("G2 Schema: 非白名单区块全部被硬拒绝", rejected, bad_keys)

    # 2. 负向行为门禁：真实构造坏配置 AUTO-MAS 目录 + 5 类外部/账本异常
    day = "2026-11-28"
    tmp = tmpdir("iron-g2-")
    sd = tmp / "state"
    sd.mkdir()
    bad_automas = _g2_make_broken_automas(tmp)
    _g2_write_collect_retry(sd, day, {
        "run_id": f"{day}/endfield/c1", "routes": ["AutoCollectRoute16"],
        "passed": [], "failed": ["AutoCollectRoute16"], "unknown": ["AutoCollectRoute17"],
        "recurrent": ["AutoCollectRoute16"], "blocked_again": True, "note": "还是没通",
    })
    makeup._write_marker(sd, day, {
        "MAA": {"result": makeup.FAILED, "run_id": f"{day}/ark/f1", "note": "还是没成"},
        "MaaEnd": {"result": makeup.NO_RECORD, "run_id": f"{day}/endfield/f2", "note": "超时"},
    })
    stagegate._note_due(sd, _at(9, 0), "早班", {
        "verdict": stagegate.NO, "pulled": True, "stage": "YW-4", "why": "还没开到这关", "others": [],
    })

    check("G2 负向: retry_line / makeup_line / stagegate.report_line 全部返回空串",
          (report.retry_line(sd, day), report.makeup_line(sd, day), stagegate.report_line(sd, day)),
          ("", "", ""))

    # 构造带真实 errwatch 捕手的日志监听，核验报错 100% 落入企微告警通道
    class _AlertSpy(errwatch.ErrorKindAlert):
        def __init__(self):
            super().__init__(types.SimpleNamespace(send=lambda *a, **k: []), state_dir=tmp / "ew")
            self.captured: list[tuple[str, str]] = []

        def _take(self, record):
            self.captured.append((record.name, record.getMessage()))

    spy = _AlertSpy()
    ark_logger = logging.getLogger("ark")
    ark_logger.addHandler(spy)

    # 构造带正常成功趟 + 失败趟 + incomplete + 未核实 + 未读理智的混合当日账本
    entries = [
        {"run_id": f"{day}/ark/ok1", "script": "MAA", "user": "arknights", "ok": True,
         "started": f"{day}T09:00:00+08:00", "finished": f"{day}T09:12:00+08:00",
         "failed_tasks": [], "raw": {"stages": ["1-7"], "run_times": 5, "sanity_spent": 60, "sanity": 10}},
        {"run_id": f"{day}/ark/fail1", "script": "MAA", "user": "arknights", "ok": False,
         "started": f"{day}T09:15:00+08:00", "finished": f"{day}T09:17:00+08:00",
         "failed_tasks": ["基建换班"], "raw": {}},
        {"run_id": f"{day}/endfield/ok2", "script": "MaaEnd", "user": "endfield", "ok": True,
         "started": f"{day}T09:20:00+08:00", "finished": f"{day}T09:30:00+08:00",
         "failed_tasks": [], "incomplete": "MaaEnd 这一轮有 1 项没干成：自动采集没走路线",
         "raw": {"tasks_done": ["赠送干员礼物", "自动采集"],
                 "tasks_evidence": {"赠送干员礼物": "获得 信用 ×400"},
                 "maaend_farm": "基质刷取", "maaend_farm_runs": 2, "maaend_sanity_unfit": "没对上"}},
        {"run_id": f"{day}/endfield/ok3", "script": "MaaEnd", "user": "endfield", "ok": True,
         "started": f"{day}T09:32:00+08:00", "finished": f"{day}T09:45:00+08:00",
         "failed_tasks": [],
         "raw": {"tasks_done": ["赠送干员礼物", "装备制造"],
                 "tasks_evidence": {"赠送干员礼物": "获得 信用 ×400"},
                 "tasks_trail": {"装备制造": {"found": False, "unread": True}},
                 "maaend_farm": "基质刷取", "maaend_farm_runs": 2, "maaend_sanity_unfit": "没对上"}},
        {"run_id": f"{day}/wuwa/inc1", "script": "OK-WW", "user": "wuwa", "ok": True,
         "started": f"{day}T09:46:00+08:00", "finished": f"{day}T09:49:00+08:00",
         "failed_tasks": [], "incomplete": "OK-WW 这一轮有 1 项没干成：周本奖励没领：结晶波片不足",
         "raw": {"okww_step_errors": ["周本（奖励没领：结晶波片不足，这一趟没打）"]}},
        {"run_id": f"{day}/wuwa/upd1", "script": "OK-WW", "user": "wuwa", "ok": False, "transitional": True,
         "started": f"{day}T09:50:00+08:00", "finished": f"{day}T09:51:00+08:00",
         "failed_tasks": [], "raw": {"okww_restart_dialog": True}},
    ]

    eng = _g2_report_eng(sd, bad_automas)
    plan_mod._last_error.clear()
    # 严禁 mock plan.next_plan！仅屏蔽外部联网与本地缓存路径，真实运行 plan.next_plan(bad_automas)
    crash = _g2_fake_banners(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("卡池源连接超时")))
    with mock.patch.object(plan_mod, "maintenance_lines", lambda _d: []), \
         mock.patch.object(plan_mod, "activity_countdown", lambda _d: ""), \
         mock.patch.object(report, "banners", crash):
        with mock.patch.object(okww_overlay, "nest_patch_present", return_value=False), \
             mock.patch.object(annihilation.WeeklyGate, "settings", return_value={"本周已完成": None, "当前": ""}):
            title_crash, body_crash = report._compose_daily(eng, day, entries)
        check("G2 负向(真实 plan.next_plan + 卡池崩 + 多类异常): 日报 0 字节报错/读不到/补丁未贴文案",
              _g2_bad_words(title_crash + body_crash), [])
        # Wave-2 白名单收口：卡池整段崩时仅推群与技术日志，日报彻底省略（零报错/没取到文案进日报）
        check("G2 卡池整段崩：日报严格省略卡池错误文案（仅推群）",
              "没取到" not in body_crash and "卡池源连接超时" not in body_crash, True)
        check("G2 负向(真实 plan.next_plan): 日报保留正常白名单产出、明日安排正常项与中性标题",
              ("今日日报" in title_crash, "全绿" in title_crash,
               "✅ 明日方舟" in body_crash, "✅ 终末地" in body_crash,
               "📅 明日安排" in body_crash, "体力刷 模拟领域" in body_crash),
              (True, False, True, True, True, True))

        # 补充直测 plan.py 另外两处读不到：周本记账读不到 + scripts.yaml 坏 YAML
        wb_dir = tmp / "wb_cfg"
        wb_dir.mkdir()
        (wb_dir / "FarmEchoTask.json").write_text(json.dumps({
            "Teleport to Boss": "Weekly Challenge", "Boss Level": "90", "Which Weekly Boss to Teleport": 1,
        }), encoding="utf-8")
        with mock.patch("ark_relay.features.weeklyboss.WeeklyBossGate.settings", side_effect=OSError("locked")):
            wb_out = plan_mod._okww_extra_bit(wb_dir, ["Teleport and Farm 4C Echo"], {})
        check("G2 负向(周本记账读不到): 日报省略该项且 0 读不到词", wb_out, "")

        bad_quick = tmp / "bad_quick"
        (bad_quick / "config").mkdir(parents=True)
        (bad_quick / "config" / "scripts.yaml").write_text("order: [\n", encoding="utf-8")
        qd = bad_quick / "data" / "ww" / "Default" / "ConfigFile"
        qd.mkdir(parents=True)
        (qd / "DailyTask.json").write_text(json.dumps({
            "Which to Farm": "Simulation Challenge", "Material Selection": "Shell Credit",
            "Additional Tasks to Run After Daily Task": ["Some Task"],
        }), encoding="utf-8")
        q_bits = plan_mod._okww_plan_bits(bad_quick)
        check("G2 负向(scripts.yaml 坏 YAML): 日报省略附加任务且 0 读不到词",
              any("读不到" in b or "附加" in b for b in q_bits), False)

        # 注入 1b: 单游戏卡池拉取失败 + render 仅出白名单正常行
        pool_partial = banners.render(
            [banners.Banner("终末地", "常驻寻访", ("管理员",),
                            datetime(2026, 11, 20, 4, 0), datetime(2026, 12, 10, 4, 0))],
            datetime(2026, 11, 28, 22, 0), {},
            notes={"鸣潮": "时间见官方活动日历"}, failed=["明日方舟", "鸣潮"],
        )
        check("G2 负向(单游戏卡池失败): banners.render 仅出正常行，0 失败/取不到词",
              ("常驻寻访" in pool_partial, any(w in pool_partial for w in ("失败", "取不到", "未能读取", "读不到"))),
              (True, False))

        # 注入 5: 瞬态重试耗尽（maintenance._get 连续超时耗尽重试）-> 中间重试仅 INFO，耗尽后由 today() 记 WARNING 直达企微群
        tries = []

        def _timeout_open(*_a, **_k):
            tries.append(1)
            raise TimeoutError("timed out")

        failed_maint: list[str] = []
        with mock.patch.object(notify, "_sleep", lambda _s: None), \
             mock.patch.object(maintenance, "_sleep", lambda _s: None), \
             mock.patch.object(maintenance.urllib.request, "urlopen", _timeout_open):
            got_m = maintenance.today(
                now=_at(9, 0),
                sources={"明日方舟": lambda _n: maintenance._get("https://ak.invalid/bulletin")},
                failed=failed_maint,
            )
        check("G2 负向(瞬态耗尽): 重试耗尽后返回空并记入 failed，不抛异常",
              (got_m, failed_maint, len(tries)), ({}, ["明日方舟"], maintenance.GET_ATTEMPTS))
    ark_logger.removeHandler(spy)
    plan_mod._last_error.clear()

    # 校验报错通道 100% 收到卡池崩、plan 全部 7+1 处异常、未读/未核实告警与瞬态耗尽告警
    msgs = "\n".join(m for _, m in spy.captured)
    check("G2 告警通道收到卡池崩溃 WARNING", "卡池那一段整体失败" in msgs, True)
    check("G2 告警通道收到终末地未核实/未读理智 WARNING",
          ("没读到游戏内完成证据" in msgs and "理智" in msgs), True)
    check("G2 缺读数去重：已报 incomplete 的记录（#238 形态）不经日报二次复报",
          (f"{day}/endfield/ok2" in msgs, f"{day}/wuwa/inc1" in msgs, "周本（奖励没领" in msgs),
          (False, False, False))

    # 晚班正式日报重跑同一天账本（新建 State 跨进程/跨班次复读持久化标记），绝不重播早班已告警的同一项（消 #239+#241）
    spy_eve = _AlertSpy()
    ark_logger.addHandler(spy_eve)
    try:
        report._alert_daily_missing_readings(entries, state=_g2_report_eng(sd).state, day=day)
        eve_replay_msgs = [m for _, m in spy_eve.captured]
        # 同一天晚班新落地一趟非 incomplete 且缺读数的记录，应照常报 1 次；已由 _push_unverified 推过群的项不再复报
        eve_st = _g2_report_eng(sd).state
        eve_st.store.update("marks", f"alerted:{day}", lambda cur: [*(cur or []), f"没证据|OK-WW:{day}/wuwa/ok2:日常奖励"])
        new_entries = [
            *entries,
            {"run_id": f"{day}/wuwa/ok2", "script": "OK-WW", "user": "wuwa", "ok": True,
             "started": f"{day}T21:30:00+08:00", "finished": f"{day}T21:40:00+08:00",
             "failed_tasks": [], "raw": {"okww_steps": ["日常奖励（未核实）", "周常乐园（没读到）"]}},
        ]
        report._alert_daily_missing_readings(new_entries, state=eve_st, day=day)
        eve_new_msgs = [m for _, m in spy_eve.captured]
    finally:
        ark_logger.removeHandler(spy_eve)
    check("G2 缺读数持久化防重：晚班不重播早班同项，新记录照常报且跳过 _push_unverified 已报项",
          (eve_replay_msgs, len(eve_new_msgs),
           any("未读到完整结果" in m and f"{day}/wuwa/ok2" in m for m in eve_new_msgs),
           any("没读到游戏内完成证据" in m for m in eve_new_msgs)),
          ([], 1, True, False))
    check("G2 告警通道收到瞬态耗尽 WARNING",
          any("维护公告：明日方舟 官方公告取不到" in m for _, m in spy.captured), True)
    check("G2 告警通道 100% 收到 plan.next_plan 全部读不到/未贴补丁 WARNING",
          ("巢穴补丁没贴上" in msgs, "FarmEchoTask.json 读不到" in msgs,
           "周本记账读不到" in msgs, "scripts.yaml 读不到" in msgs,
           "plans.yaml 里找不到" in msgs, "剿灭本周进度读不到" in msgs,
           "明日方舟关卡设置读不到" in msgs, "终末地理智计划配置读不懂" in msgs),
          (True, True, True, True, True, True, True, True))


def _g2_title_and_no_blackhole_checks() -> None:
    """G2 补充实测：杜绝日报标题误标全绿（6 类隐性异常逐一核验）+ 消灭采集补跑/#28 静默黑洞。"""
    from ark_relay.core import notify, texts
    from ark_relay.features import makeup, report, stagegate

    day = "2026-11-28"

    def entry(rid: str, script: str, user: str, t0: str, t1: str, raw: dict) -> dict:
        return {"run_id": f"{day}/{rid}", "script": script, "user": user, "ok": True,
                "started": f"{day}T{t0}:00+08:00", "finished": f"{day}T{t1}:00+08:00",
                "failed_tasks": [], "raw": raw}

    clean_entry = entry("ark/clean1", "MAA", "arknights", "09:00", "09:10",
                        {"stages": ["1-7"], "run_times": 4, "sanity_spent": 48, "sanity": 20})

    def compose(extra: list[dict], setup_state=None) -> tuple[str, str]:
        """干净趟 + extra 趟出日报（setup_state 先往当日状态目录里写异常记录）。"""
        sd = tmpdir("iron-g2-title-") / "state"
        sd.mkdir()
        if setup_state:
            setup_state(sd)
        with mock.patch.object(report, "banners", _g2_fake_banners(lambda *a, **k: ([], {}))):
            return report._compose_daily(_g2_report_eng(sd), day, [clean_entry, *extra])

    # 0. 全干净基线：必须保持 全绿 ✅
    check("G2 标题基线: 全干净无异常保持 全绿 ✅", compose([])[0], "📋 11-28 · 全绿 ✅")

    # 1–3. MaaEnd 理智消耗读数缺失 / MaaEnd 自动采集部分失败（done < total）/ OK-WW 步骤含「没读到」
    neutral = "📋 11-28 · 今日日报"
    for name, bad in (
        ("MaaEnd 理智缺失", entry("endfield/s1", "MaaEnd", "endfield", "09:15", "09:25",
                               {"maaend_farm": "基质刷取", "maaend_farm_runs": 2})),
        ("MaaEnd 采集 2/5 部分失败", entry("endfield/c1", "MaaEnd", "endfield", "09:15", "09:30",
                                      {"maaend_collect_done": 2, "maaend_collect_total": 5})),
        ("OK-WW 步骤没读到", entry("wuwa/w1", "OK-WW", "wuwa", "09:35", "09:45",
                                {"okww_runs": 2, "okww_farm": "无音区", "okww_steps": ["周常乐园（没读到）"]})),
    ):
        title, body = compose([bad])
        check(f"G2 标题防误绿({name}): 中性「今日日报」且 0 报错词", (title, _g2_bad_words(title + body)), (neutral, []))

    # 4–6. 当日 collect-retry 失败 / makeup 失败 / stagegate 拦截
    for name, setup_state in (
        ("collect-retry 失败",
         lambda sd: _g2_write_collect_retry(sd, day, {"passed": [], "failed": ["AutoCollectRoute16"]})),
        ("makeup 失败", lambda sd: makeup._write_marker(sd, day, {
            "MAA": {"result": makeup.FAILED, "run_id": "r1", "note": "还是没成"},
        })),
        ("stagegate 拦截", lambda sd: stagegate._note_due(sd, _at(9, 0), "早班", {
            "verdict": stagegate.NO, "alarm_only": True, "stage": "YW-4", "why": "走不到",
        })),
    ):
        check(f"G2 标题防误绿({name}): 中性「今日日报」", compose([], setup_state)[0], neutral)

    # 7. 消灭自愈静默黑洞：COLLECT_RETRY_OK 必走企微群（非 log-only）
    check("G2 零黑洞: COLLECT_RETRY_OK 走企微群 route='group'",
          notify.route_of(texts.COLLECT_RETRY_OK, alert=True), "group")


def _g2_hardening_checks() -> None:
    """G2 配套加固校验：texts.py 结构化人话错因（去盲盒）+ notify.py 写盘异常 fail-closed 留机锁。"""
    from ark_relay.core import notify, texts
    from ark_relay.features import modes, shutdown as sd

    # 1. texts.py 去盲盒：结构化中文原因 + 关键上下文 + 0 盲盒话术
    check("G2 去盲盒: RELAY_ERROR_UNREAD 已删除", hasattr(texts, "RELAY_ERROR_UNREAD"), False)
    r_http = texts.relay_error_body("ark.banners", "公告拉取失败 ｜ HTTP Error 503: Service Unavailable", "09:05:00")
    r_key = texts.relay_error_body("ark.service", "Traceback: KeyError 'stage'", "09:06:00")
    r_file = texts.relay_error_body("ark.config", "FileNotFoundError: [Errno 2] 'QueueConfig.json'", "09:07:00")
    r_alien = texts.format_fault_reason("解析活动数据出错 ｜ CustomAlienProtocolFailure: 0xdeadbeef")
    check("G2 去盲盒: HTTP 503 输出状态码且无英文/盲盒",
          ("状态码 503" in r_http, texts.plain(r_http), "这种报错中继还不认识" in r_http), (True, [], False))
    check("G2 去盲盒: KeyError 输出直白原因且无盲盒",
          ("读取数据时缺少必要内容" in r_key, texts.plain(r_key), "这种报错中继还不认识" in r_key), (True, [], False))
    check("G2 去盲盒: FileNotFoundError 输出原因并保留文件名",
          ("找不到要用的文件" in r_file, "QueueConfig.json" in r_file, texts.plain(r_file)), (True, True, []))
    check("G2 去盲盒: 未知异常剥离模糊词后仍保留失败谓词与错误码",
          ("发生运行异常" in r_alien, "0xdeadbeef" in r_alien, texts.plain(r_alien)), (True, True, []))

    # 2. notify.py alarm_hold 落盘异常 fail-closed：必记 ERROR + 置内存级留机锁 + 阻止自动关机
    #    （本步是本 part 最后一步：模块补丁、日志处理器与内存留机锁均由 run_parts 收尾复原）
    tmp = tmpdir("iron-g2-hold-")
    state_dir = tmp / "state"
    state_dir.mkdir()
    err_lines: list[str] = []

    class _ErrCap(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                err_lines.append(record.getMessage())

    notify.log.addHandler(_ErrCap())
    modes.set_alarm_hold = lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("disk readonly"))
    modes.in_preboot_blackout = lambda *_a, **_k: False
    n = notify.Notifier(types.SimpleNamespace(
        wecom_bot_url="", wecom_corpid="", wecom_secret="", wecom_agentid=0, wecom_touser="",
        serverchan_key="", state_dir=state_dir,
    ))
    n.note_alarm("模拟报警标题")
    check("G2 fail-closed: alarm_hold 落盘失败记录了 ERROR 日志",
          any("故障留机锁写盘失败" in m for m in err_lines), True)
    mem_info = modes.alarm_hold_info(state_dir)
    check("G2 fail-closed: 内存级留机锁已生效且保留原因与 memory_only 标记",
          (bool(mem_info), (mem_info or {}).get("reason"), (mem_info or {}).get("memory_only")),
          (True, "模拟报警标题", True))

    # 实测 shutdown.decide 在班次时间内必须因内存级留机锁拒绝自动关机（固定 21:35 触发 -> 22:15 判定，避免受真实钟点影响）
    modes.set_memory_alarm_hold(state_dir, "模拟报警标题", now=_at(21, 35))
    e = _evening_engine(tmp, {"Info": {"Name": "arknights"}, "Task": {}}, "g2-ok")
    verdict = sd.decide(e, _at(22, 15))
    check("G2 fail-closed: 内存留机锁成功阻止自动关机", (verdict.go, verdict.code), (False, "alarm-hold"))


def _part_g2_daily_whitelist_and_no_mute():
    """G2：核验日报绝对白名单、全仓零 recovered/_recovered 压错旁路、去盲盒翻译与 fail-closed 留机锁。"""
    root = _gate_root()
    hits = _g2_ast_scan(root)
    for key, label in _G2_AST_CHECKS.items():
        check(label, hits[key], [])

    _use_relay(root)
    _g2_schema_and_negative_behavior()
    _g2_title_and_no_blackhole_checks()
    _g2_hardening_checks()


# ---------------------------------------------------------------------------
# G3-Boot: 开机网络探针去海外 GitHub 依赖
# ---------------------------------------------------------------------------

def _part_g3_boot_no_github():
    """G3-Boot：核验开机路径零 raw.githubusercontent.com 且仅探测国内域名。"""
    root = _gate_root()
    raw_hits: list[str] = []
    for fp in (root / "relay" / "app_main.py", root / "relay" / "boot_stages.py"):
        require(f"G3-Boot: {fp.name} 存在", fp.is_file(), str(fp))
        txt = fp.read_text(encoding="utf-8", errors="replace")
        for idx, ln in enumerate(txt.splitlines(), 1):
            if "raw.githubusercontent.com" in ln.lower():
                raw_hits.append(f"{fp.relative_to(root).as_posix()}:{idx}: {ln.strip()[:80]}")
    check("G3-Boot: app_main.py 与 boot_stages.py 零 raw.githubusercontent.com", raw_hits, [])

    # 行为实测：直接调用 app_main._wait_for_network，核验实际探测到的域名全为国内域名
    sys.path.insert(0, str(root / "relay"))
    import app_main  # noqa: PLC0415
    probed: list[str] = []

    def getaddrinfo(host, port):
        probed.append(str(host))
        if len(probed) < 2:
            raise OSError("dns busy")
        return [(2, 1, 6, "", ("1.2.3.4", port))]

    now = [0.0]

    class _FakeTime:
        @staticmethod
        def monotonic():
            return now[0]

        @staticmethod
        def sleep(sec):
            now[0] += float(sec)

    quiet_log = types.SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None)
    orig_sock = sys.modules.get("socket")
    orig_boot = sys.modules.get("boot_stages")
    orig_time = app_main.time
    sys.modules["socket"] = types.SimpleNamespace(getaddrinfo=getaddrinfo)  # type: ignore[assignment]
    sys.modules["boot_stages"] = types.SimpleNamespace(_stop_requested=lambda: False)  # type: ignore[assignment]
    app_main.time = _FakeTime  # type: ignore[assignment]
    try:
        ok = app_main._wait_for_network(quiet_log, timeout=30.0)
    finally:
        app_main.time = orig_time
        if orig_sock is not None:
            sys.modules["socket"] = orig_sock
        if orig_boot is not None:
            sys.modules["boot_stages"] = orig_boot
        else:
            sys.modules.pop("boot_stages", None)
    check("G3-Boot 行为: 国内探针二次重试就绪", ok, True)
    check("G3-Boot 行为: 实际探测了 >= 2 个国内域名", len(probed) >= 2, True)
    check("G3-Boot 行为: 所有探针域名不含 github",
          all("github" not in h.lower() for h in probed), True)


# ---------------------------------------------------------------------------
# G4: 零硬编码最新版工具闸门（全仓扫描 + macOS 动态版本比对）
# ---------------------------------------------------------------------------

_G4_PS51_RE = re.compile(
    r"(?i)(powershell\.exe|WindowsPowerShell\\v1\.0|else\s*\(\s*powershell\b)"
)
_G4_WMIC_RE = re.compile(r"(?i)\bwmic(?:\.exe)?\b")
_G4_USR_BIN_PY_RE = re.compile(r"/usr/bin/python3\b")
_G4_VER_ID_RE = re.compile(r"\b(?:RELAY_)?PY3\d\d\b|Program Files\\+Python3\d\d\b")
# 覆盖引号外/内通配符（"Python 3.16."* 与 "Python 3.16.*"）、单项或多项 case、以及 Python 静态版本下限判断
_G4_STATIC_FLOOR_RE = re.compile(
    r"""(?:["']Python\s+3\.\d+\.?["']\*|["']Python\s+3\.\d+\.\*["']|\bPython\\?\s+3\.\d+\.\*|\bsys\.version_info\s*(?:>=|<=|<|>|==|!=)\s*\(\s*3\s*,\s*\d+|\.startswith\(\s*\(?["']Python\s+3\.\d+)"""
)
_G4_BARE_PY3_RE = re.compile(r"(?:^|[;&|(\s`=])python3(?:\s|$)")
# 逐行规则（守卫自身的规则定义/提示行除外）
_G4_LINE_RULES = (
    ("ps51", _G4_PS51_RE), ("wmic", _G4_WMIC_RE), ("usr_py", _G4_USR_BIN_PY_RE),
    ("ver_id", _G4_VER_ID_RE), ("static_floor", _G4_STATIC_FLOOR_RE),
)
# 命中类别 -> 门禁标签（按此顺序逐项断言零命中）
_G4_CHECKS = {
    "ps51": "G4: 全仓零 PowerShell 5.1 活跃调用",
    "wmic": "G4: 全仓零 wmic 活跃调用",
    "usr_py": "G4: 全仓零 /usr/bin/python3 活跃调用",
    "ver_id": "G4: 全仓零 PY3xx / Python3xx 硬编码命名与路径",
    "static_floor": "G4: 全仓零静态 Python 版本 floor（覆盖全 scripts/ 与 relay/）",
    "bare_py": "G4: scripts/mac/*.sh 零裸 python3",
    "env_shebang": "G4: scripts/mac/*.py 零 #!/usr/bin/env python3",
}

# 按（相对路径 -> 行特征子串元组）精准豁免守卫脚本自身的规则定义/提示行，绝不做整文件豁免
_G4_DETECTOR_LINE_MARKERS: dict[str, tuple[str, ...]] = {
    "scripts/mac/lint-repo.sh": (
        'echo "▶ 1/4 ',
        'ok "全仓 0 处 ',
        "re.compile(",
        '", "wmic调用",',
        '", "系统旧版Python",',
    ),
    "scripts/mac/lib/shutdown_guard.py": (
        r"\bwmic(?:\.exe)?\b[^\r\n]*\bcall\s+(?:shutdown|reboot|Win32Shutdown)",
        r"(?:shutdown|logoff|cmd|pwsh|powershell|wmic|rundll32)(?:\.exe)?$",
    ),
    "scripts/mac/winps.sh": (
        r"grep -qE '\bssh\b|\bwmic\b'",
        'echo "winps: 脚本里出现了 ssh 或 wmic',
        'echo "       PowerShell 侧请用 Get-CimInstance 取代 wmic',
    ),
}


def _strip_shell_quotes(line: str) -> str:
    """移除单双引号字面量，仅保留脚本命令骨架用于检测裸 python3。"""
    s = re.sub(r"'[^']*'", "''", line)
    return re.sub(r'"[^"]*"', '""', s)


def _g4_is_detector_line(rel: str, st: str) -> bool:
    """按行特征表精准判断该行是否属于守卫自身的规则定义/提示行，严禁整文件放行。"""
    markers = _G4_DETECTOR_LINE_MARKERS.get(rel)
    if markers and any(m in st for m in markers):
        return True
    if rel == "relay/ark_relay/features/automas_keeper.py":
        return "powershell" in st.lower() and "process" in st.lower()
    return rel == "packaging/build.py" and "PY_VERSION" in st


def _g4_scan_repo(root: Path) -> dict[str, list[str]]:
    """全仓扫描 relay/ packaging/ scripts/ 违禁旧工具、静态版本 floor、硬编码版本号与裸 python3。"""
    skip_dirs = {"__pycache__", ".git", "fixtures", "tests", ".venv-relaytest"}
    code_exts = {".py", ".sh", ".ps1", ".cmd", ".bat", ".plist"}
    res: dict[str, list[str]] = {k: [] for k in _G4_CHECKS}
    for base in (root / "relay", root / "packaging", root / "scripts"):
        for p in _iter_files(base, skip_dirs, code_exts):
            rel = p.relative_to(root).as_posix()
            text = p.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()
            if rel.startswith("scripts/mac/") and p.suffix == ".py" and lines:
                if lines[0].strip() == "#!/usr/bin/env python3":
                    res["env_shebang"].append(f"{rel}:1: {lines[0]}")
            _g4_scan_file_lines(rel, p.suffix, text, lines, res)
    return res


def _g4_scan_file_lines(rel: str, suffix: str, text: str, lines: list[str], res: dict[str, list[str]]) -> None:
    """逐行检查单个源码文件的违禁工具调用、静态版本 floor 与裸 python3。"""
    check_bare = (
        suffix == ".sh"
        and (rel.startswith("scripts/mac/") or rel == "scripts/ci/relay-tests.sh")
        and not (rel == "scripts/ci/relay-tests.sh" and "Darwin" in text)
    )
    for idx, raw in enumerate(lines, 1):
        st = raw.strip()
        if not st:
            continue
        if idx > 1 and (st.startswith("#") or st.startswith("//") or st.lower().startswith("rem ")):
            continue
        if not _g4_is_detector_line(rel, st):
            for key, rule in _G4_LINE_RULES:
                if rule.search(raw):
                    res[key].append(f"{rel}:{idx}: {st[:80]}")
        if check_bare and not (rel == "scripts/mac/lint-repo.sh" and "bare_re" in st):
            code_part = _strip_shell_quotes(raw.split("#", 1)[0])
            if _G4_BARE_PY3_RE.search(code_part) and "/python3" not in code_part:
                res["bare_py"].append(f"{rel}:{idx}: {st[:80]}")


def _py_version(exe: str) -> tuple[tuple[int, int, int] | None, str]:
    """跑 `<exe> --version`，返回 ((主, 次, 补丁) 或 None, 原始输出)。"""
    out = subprocess.check_output([exe, "--version"], text=True, timeout=10).strip()
    m = re.search(r"Python\s+(\d+)\.(\d+)\.(\d+)", out)
    return (tuple(int(x) for x in m.groups()) if m else None), out


def _g4_verify_macos_dynamic(root: Path) -> None:
    """macOS 运行时动态核验：called_ver == max_installed_ver（含 micro 补丁位，零硬编码版本号）。"""
    cellar = Path("/opt/homebrew/Cellar")
    installed: list[tuple[int, int, int]] = []
    if cellar.is_dir():
        for d in cellar.glob("python@*"):
            for vd in d.iterdir():
                if vd.is_dir() and (m := re.match(r"^(\d+)\.(\d+)\.(\d+)", vd.name)):
                    installed.append(tuple(int(x) for x in m.groups()))
    require("G4 macOS: Homebrew Cellar 存在已装 Python", len(installed) > 0)
    max_ver = max(installed)

    brew_py = Path("/opt/homebrew/bin/python3")
    require("G4 macOS: /opt/homebrew/bin/python3 可执行", brew_py.is_file())
    cur_ver, out_v = _py_version(str(brew_py))
    require("G4 macOS: 解析 /opt/homebrew/bin/python3 版本成功", cur_ver is not None, out_v)
    check("G4 macOS: /opt/homebrew/bin/python3 版本 == 本机最高已装版本", cur_ver, max_ver)

    rp_sh = root / "scripts" / "mac" / "lib" / "relay-python.sh"
    r_rp = subprocess.run(["bash", str(rp_sh)], capture_output=True, text=True, timeout=15)
    check("G4 macOS: relay-python.sh 退出码 0", r_rp.returncode, 0)
    if r_rp.returncode == 0:
        res_ver, _ = _py_version(r_rp.stdout.strip().splitlines()[-1])
        check("G4 macOS: relay-python.sh 返回解释器版本 == 最高版本", res_ver, max_ver)

    # 补丁位动态拦截自证：伪造同主次版本更高 micro 补丁（如 cur + 1），relay-python.sh 必须返回 RC=4
    fake_cellar = tmpdir("iron-g4-cellar-")
    (fake_cellar / f"python@{cur_ver[0]}.{cur_ver[1]}" / f"{cur_ver[0]}.{cur_ver[1]}.{cur_ver[2] + 1}").mkdir(parents=True)
    r_micro = subprocess.run(
        ["bash", str(rp_sh)],
        capture_output=True, text=True,
        env={**os.environ, "RELAY_HOMEBREW_CELLAR": str(fake_cellar)},
        timeout=15,
    )
    check("G4 macOS: relay-python.sh 同主次旧补丁版本拦截 (RC=4)", r_micro.returncode, 4)


def _part_g4_zero_hardcode_tool_gate():
    """G4：核验全仓零 5.1 / 零 wmic / 零旧 Python 硬编码，且 macOS 动态满足 called_ver == max_installed_ver。"""
    root = _gate_root()
    res = _g4_scan_repo(root)
    for key, label in _G4_CHECKS.items():
        check(label, res[key], [])

    # B2 仓外演练脚本检查（仅在未用 ARK_IRON_GATE_ROOT 切向沙箱且文件存在时执行）
    if not os.environ.get("ARK_IRON_GATE_ROOT") and _B2_REH.is_file():
        b2_txt = _B2_REH.read_text(encoding="utf-8", errors="replace")
        check("G4 B2: relay_shift_rehearsal.py 零 powershell.exe", "powershell.exe" in b2_txt.lower(), False)
        check("G4 B2: relay_shift_rehearsal.py 零旧 automas Python 3.12 路径",
              r"D:\ark\automas\environment\python\python.exe" in b2_txt, False)

    if sys.platform == "darwin":
        _g4_verify_macos_dynamic(root)


# ---------------------------------------------------------------------------
# G5: 分层北京时间断电硬锁（全 16 入口覆盖 + 7 边界时刻行为实测）
# ---------------------------------------------------------------------------

_G5_IN_REPO_ENTRIES = (
    "scripts/mac/adbdo.sh",
    "scripts/mac/deploy-relay.sh",
    "scripts/mac/estop.sh",
    "scripts/mac/lib/deploy-pkg.sh",
    "scripts/mac/lib/shutdown_guard.py",
    "scripts/mac/mas-api.py",
    "scripts/mac/okww-task.sh",
    "scripts/mac/publish-cos.py",
    "scripts/mac/stream-ins.sh",
    "scripts/mac/techlog.py",
    "scripts/mac/watch-run.sh",
    "scripts/mac/wingui.sh",
    "scripts/mac/winps.sh",
    "scripts/mac/winrun.sh",
)

# 7 个核心边界时刻（北京时间 +08:00）：(ISO 时间, Tier1 预期阻塞, Tier2 预期阻塞)
_G5_BOUNDARY_CASES = (
    ("2026-11-28T08:21:59+08:00", False, False),
    ("2026-11-28T08:25:00+08:00", False, True),
    ("2026-11-28T08:39:59+08:00", False, True),
    ("2026-11-28T08:40:00+08:00", True, True),
    ("2026-11-28T08:45:59+08:00", True, True),
    ("2026-11-28T08:46:00+08:00", False, True),
    ("2026-11-28T08:47:00+08:00", False, False),
)


def _rc(cmd: list[str], env: dict, timeout: float = 15) -> int:
    """跑一次真实子进程（输出全部收下不打印），返回退出码。"""
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout).returncode


def _part_g5_tiered_powercut_guard():
    """G5：核验全部 16 入口挂载分层断电硬锁，并在 7 个边界时刻做真实行为实测。"""
    root = _gate_root()
    pc_py = root / "scripts" / "mac" / "lib" / "powercut_guard.py"
    pc_sh = root / "scripts" / "mac" / "lib" / "powercut-guard.sh"
    require("G5: powercut_guard.py 存在", pc_py.is_file(), str(pc_py))
    require("G5: powercut-guard.sh 存在", pc_sh.is_file(), str(pc_sh))

    # 1. 静态覆盖核验：14 个仓内入口必须全部接入 powercut-guard.sh 或 powercut_guard
    missing_guard: list[str] = []
    for rel in _G5_IN_REPO_ENTRIES:
        fp = root / rel
        if not fp.is_file():
            missing_guard.append(f"{rel}(文件不存在)")
            continue
        txt = fp.read_text(encoding="utf-8", errors="replace")
        if "powercut-guard.sh" not in txt and "powercut_guard" not in txt:
            missing_guard.append(rel)
    check("G5 静态覆盖: 14 个仓内 Mac->游戏机入口全部接入断电硬锁", missing_guard, [])

    # B2 仓外 2 个入口核验（verify.py + relay_shift_rehearsal.py）
    b2_on = not os.environ.get("ARK_IRON_GATE_ROOT") and _B2_REH.is_file()
    if b2_on and _B2_VERIFY.is_file():
        check("G5 B2: verify.py 接入第 1 层断电硬锁", "powercut_guard" in _B2_VERIFY.read_text(encoding="utf-8"), True)
        b2_reh_txt = _B2_REH.read_text(encoding="utf-8")
        check("G5 B2: relay_shift_rehearsal.py 复用 powercut_guard 第 2 层断电硬锁 RC=78",
              ("RC_POWERCUT_BLOCKED = 78" in b2_reh_txt and "import powercut_guard" in b2_reh_txt), True)

    # 2. 公共 Python 库 7 边界时刻实测（API + CLI 子进程，全平台运行）；POSIX 平台同时实测 powercut-guard.sh
    pcg = _load_module_from("iron_powercut_guard", pc_py)
    sub_jobs: list[tuple[str, list[str], dict[str, str], object, str]] = []
    for ts, want_t1, want_t2 in _G5_BOUNDARY_CASES:
        dt_bj = pcg.parse_beijing_clock(ts)
        env = {**os.environ, "ARK_CLOCK_OVERRIDE": ts}
        for tier, want in ((1, want_t1), (2, want_t2)):
            allowed, _ = pcg.check_powercut(tier=tier, caller="gate", now=dt_bj)
            check(f"G5 API Tier{tier} {ts[11:19]}", not allowed, want)
            sub_jobs.append((f"G5 CLI Tier{tier} {ts[11:19]}",
                             [sys.executable, str(pc_py), "check", "--tier", str(tier), "--caller", "gate"],
                             env, 78 if want else 0, "eq"))
            if os.name == "posix":
                sub_jobs.append((f"G5 SH Tier{tier} {ts[11:19]}",
                                 ["bash", "-c", f'. "{pc_sh}" && ark_powercut_guard {tier} gate'],
                                 env, 78 if want else 0, "eq"))

    # 3. POSIX 平台：实测真实入口脚本（全程用桩命令隔离网络）
    if os.name == "posix":
        # 构造桩命令目录：ssh / scp / open / git / moonlight 一律立刻返回非 78 退出码，确保零真实发包或误启桌面程序
        stub = tmpdir("iron-g5-stub-")
        for tool, body in (
            ("ssh", "#!/bin/sh\nexit 99\n"),
            ("scp", "#!/bin/sh\nexit 99\n"),
            ("open", "#!/bin/sh\nexit 99\n"),
            ("moonlight", "#!/bin/sh\nexit 99\n"),
            ("git", "#!/bin/sh\necho not-main\nexit 0\n"),
        ):
            fp = stub / tool
            fp.write_text(body, encoding="utf-8")
            fp.chmod(fp.stat().st_mode | stat.S_IXUSR)

        base_env = {
            **os.environ,
            "PATH": f"{stub}:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "ARK_HOST": "127.0.0.1",
            "ARK_MAS_PORT": "1",
            "ARK_MOONLIGHT_BIN": str(stub / "moonlight"),
            "TECHLOG_PROBE": "127.0.0.1:1",
            "TECHLOG_PROBE_TIMEOUT": "0.2",
            "ARK_ACTION_LOG": "/dev/null",
        }

        def env_at(ts: str) -> dict[str, str]:
            return {**base_env, "ARK_CLOCK_OVERRIDE": ts}

        # 代表性第 1 层入口：08:40 & 08:45 必返 78；08:25 绝不返 78（不误杀只读探活）
        tier1_cmds = (
            ("winps.sh", ["bash", str(root / "scripts/mac/winps.sh"), "Write-Output ok"]),
            ("winrun.sh", ["bash", str(root / "scripts/mac/winrun.sh"), "--cmd", "echo ok"]),
            ("wingui.sh", ["bash", str(root / "scripts/mac/wingui.sh"), "shot"]),
            ("stream-ins.sh", ["bash", str(root / "scripts/mac/stream-ins.sh")]),
            ("mas-api.py", [sys.executable, str(root / "scripts/mac/mas-api.py"), "paths"]),
            ("techlog.py", [sys.executable, str(root / "scripts/mac/techlog.py"), "red"]),
        )
        for name, cmd in tier1_cmds:
            for ts in ("2026-11-28T08:40:00+08:00", "2026-11-28T08:45:59+08:00"):
                sub_jobs.append((f"G5 真实入口 Tier1 {name} @ {ts[11:19]} -> RC=78", cmd, env_at(ts), 78, "eq"))
            sub_jobs.append((f"G5 真实入口 Tier1 {name} @ 08:25:00 不误杀 (RC!=78)",
                             cmd, env_at("2026-11-28T08:25:00+08:00"), 78, "ne"))

        # 代表性第 2 层入口：将 deploy-relay.sh 挂入无 git 仓库的隔离镜像目录（保真测试其断电硬锁），
        # 在 08:25 / 08:40 / 08:46 必返 78；在 08:21 / 08:47 放行过关后即因非 main 分支秒退 2（绝不触发测试或网络）。
        stage_repo = tmpdir("iron-g5-deploy-")
        (stage_repo / "relay").mkdir()
        stage_mac = stage_repo / "scripts" / "mac"
        stage_mac.mkdir(parents=True)
        os.symlink(root / "scripts" / "mac" / "lib", stage_mac / "lib")
        staged_deploy = stage_mac / "deploy-relay.sh"
        staged_deploy.write_text((root / "scripts" / "mac" / "deploy-relay.sh").read_text(encoding="utf-8"), encoding="utf-8")
        staged_deploy.chmod(0o755)
        deploy_cmd = ["bash", str(staged_deploy)]
        for ts in ("2026-11-28T08:25:00+08:00", "2026-11-28T08:40:00+08:00", "2026-11-28T08:46:00+08:00"):
            sub_jobs.append((f"G5 真实入口 Tier2 deploy-relay.sh @ {ts[11:19]} -> RC=78", deploy_cmd, env_at(ts), 78, "eq"))
        for ts in ("2026-11-28T08:21:59+08:00", "2026-11-28T08:47:00+08:00"):
            sub_jobs.append((f"G5 真实入口 Tier2 deploy-relay.sh @ {ts[11:19]} 放行 (RC!=78)", deploy_cmd, env_at(ts), 78, "ne"))

        # B2 第 2 层入口实测（relay_shift_rehearsal.py，显式指向 127.0.0.1 与桩 ssh 确保零真连；同时覆盖 HH:MM:SS）
        if b2_on:
            reh_cmd = [sys.executable, str(_B2_REH), "--mode", "preflight", "--host", "127.0.0.1", "--ssh-timeout", "2"]
            for ts in ("08:22:00", "2026-11-28T08:25:00+08:00", "2026-11-28T08:40:00+08:00", "08:46:59"):
                sub_jobs.append((f"G5 B2 Tier2 relay_shift_rehearsal.py @ {ts} -> RC=78", reh_cmd, env_at(ts), 78, "eq"))
            for ts in ("08:21:59", "08:47:00"):
                sub_jobs.append((f"G5 B2 Tier2 relay_shift_rehearsal.py @ {ts} 放行进桩探活 (RC=20，非崩溃/非78)",
                                 reh_cmd, env_at(ts), 20, "eq"))

    from _parts import run_pooled
    rcs = run_pooled(lambda job: _rc(job[1], job[2], timeout=15), sub_jobs, max_workers=8)
    for (label, _cmd, _env, want, op), rc in zip(sub_jobs, rcs, strict=True):
        check(label, rc if op == "eq" else (rc != want), want if op == "eq" else True)


# ---------------------------------------------------------------------------
# G6: D213 私有工具禁加密（跨 3 私有仓扫描，支持 ARK_IRON_GATE_REPOS 严格覆写）
# ---------------------------------------------------------------------------

_G6_SKIP_DIRS = {
    ".git", ".build", ".swiftpm", "build", ".gradle", "node_modules",
    "__pycache__", ".venv-relaytest", "Vendor", "Data", "Layers", "fixtures", "logs", "dist",
}
_G6_CODE_EXTS = {
    ".py", ".kt", ".java", ".swift", ".ts", ".tsx", ".js", ".jsx",
    ".gradle", ".kts", ".sh", ".ps1", ".xml", ".plist",
}
_G6_CRYPTO_RE = re.compile(
    r"(AndroidKeyStore|KeyStore\.getInstance|com\.google\.crypto\.tink|AeadConfig|"
    r"EncryptedSharedPreferences|EncryptedFile|\bMasterKey\b|KeyGenParameterSpec|"
    r"SecretKeyFactory|AES/GCM|AES\.GCM|ChaChaPoly|javax\.crypto\.Cipher|"
    r"cryptography\.fernet|\bFernet\b|Crypto\.Cipher|nacl\.secret|"
    r"SecItemAdd|kSecClassGenericPassword|\bTink\b|\bAEAD\b)"
)
# 按「仓名/相对路径 -> 精准行特征」豁免兄弟仓自身 D213 禁加密单测里的禁用词表定义行（严禁整文件/目录豁免）
_G6_GUARD_LINE_MARKERS: dict[str, tuple[str, ...]] = {
    "ark-remote/Tests/ArkRemoteTests/CmdDualWriteTests.swift": (
        'for forbidden in ["import CryptoKit", "import CommonCrypto", "import Security", "SecItem", "AES.GCM"]',
    ),
}


def _part_g6_d213_no_crypto_private_repos():
    """G6：核验私有工具仓库（maa-automation / ark-remote / transit-app）零加密存储与 Keystore/Tink。"""
    root = _gate_root()
    env_repos = os.environ.get("ARK_IRON_GATE_REPOS", "").strip()
    if env_repos:
        # 显式指定 ARK_IRON_GATE_REPOS 时严格要求每个目录都存在，绝不静默跳过
        repo_paths = [Path(x).resolve() for x in env_repos.split(os.pathsep) if x.strip()]
        require("G6: ARK_IRON_GATE_REPOS 非空", len(repo_paths) > 0)
        for rp in repo_paths:
            require(f"G6: 指定扫描仓存在 ({rp})", rp.is_dir(), str(rp))
    else:
        repo_paths = [root]
        for sib in (Path.home() / "Claude" / "ark-remote", Path.home() / "Claude" / "transit-app"):
            if sib.is_dir():
                repo_paths.append(sib.resolve())

    self_file = Path(__file__).resolve()
    hits: list[str] = []
    for repo in repo_paths:
        for p in _iter_files(repo, _G6_SKIP_DIRS, _G6_CODE_EXTS):
            if p.resolve() == self_file or p.name == "test_iron_rules_gate.py":
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rel_key = f"{repo.name}/{p.relative_to(repo).as_posix()}"
            guard_markers = _G6_GUARD_LINE_MARKERS.get(rel_key, ())
            for idx, ln in enumerate(txt.splitlines(), 1):
                if guard_markers and any(mk in ln for mk in guard_markers):
                    continue
                if m := _G6_CRYPTO_RE.search(ln):
                    hits.append(f"{rel_key}:{idx}: {m.group(0)}")
    check("G6 D213: 私有工具仓零 Keystore/Tink/AEAD/Fernet 加密防护", hits, [])


# ---------------------------------------------------------------------------
# G7: Batch 3A 硬门禁（零 WMI COM / 保留 ShutdownGuardWatch / 全量 timeout= / 零裸 tasklist/taskkill）
# ---------------------------------------------------------------------------

_G7_SKIP_DIRS = {"tests", "fixtures", "__pycache__", "okww_files", ".venv-relaytest"}
_G7_WMI_RE = re.compile(r"(?i)(WbemScripting|winmgmts|Win32_Process)")
_G7_SUBPROC_FNS = frozenset({"run", "check_output", "call", "check_call"})
_G7_TK_ANY_RE = re.compile(r"(?i)\b(?:tasklist|taskkill)(?:\.exe)?\b")
_G7_TK_CMD_RE = re.compile(
    r"(?i)(?:^\s*(?:tasklist|taskkill)(?:\.exe)?\s*$|\b(?:tasklist|taskkill)\.exe\b|\b(?:tasklist|taskkill)\s+[-/])"
)
# 仅显式白名单豁免：(文件相对路径, 所在函数名) -> 允许的 taskkill 文本用途
# - echofarm._kill_on_desktop：写 Session 1 交互桌面 .bat 绕开鸣潮反作弊
_G7_TK_STRING_WHITELIST = frozenset({
    ("relay/ark_relay/features/echofarm.py", "_kill_on_desktop"),
})


def _g7_iter_prod_py(root: Path) -> list[tuple[str, Path]]:
    """收集 relay/ + packaging/ + scripts/windows/ 下所有生产 Python 文件（跳过 tests/fixtures）。"""
    return [(p.relative_to(root).as_posix(), p)
            for sub in ("relay", "packaging", "scripts/windows")
            for p in _iter_files(root / sub, _G7_SKIP_DIRS, {".py"})]


def _g7_collect_subproc_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """收集文件内 subprocess 模块别名与直接 from subprocess import 的函数别名。"""
    mod_names: set[str] = {"subprocess"}
    fn_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    mod_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for alias in node.names:
                if alias.name in _G7_SUBPROC_FNS:
                    fn_names.add(alias.asname or alias.name)
    return mod_names, fn_names


def _g7_call_strings(call: ast.Call) -> list[str]:
    """抽取函数调用实参中的所有字符串字面量片段，用于拦截隐蔽传参调用 tasklist/taskkill。"""
    vals: list[str] = []
    for arg in list(call.args) + [kw.value for kw in call.keywords]:
        for sub in ast.walk(arg):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                vals.append(sub.value)
    return vals


def _g7_is_exec_call(call: ast.Call, mod_names: set[str], fn_names: set[str]) -> bool:
    """判断 AST Call 是否为 subprocess / os.system / os.popen / Popen / 封装 run 等命令执行入口。"""
    func = call.func
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name) and func.value.id in mod_names:
            return func.attr in (_G7_SUBPROC_FNS | {"Popen"})
        if isinstance(func.value, ast.Name) and func.value.id == "os":
            return func.attr in {"system", "popen"}
        return func.attr in {"Popen", "run_ok"}
    if isinstance(func, ast.Name):
        return func.id in (fn_names | {"Popen", "run_ok", "_run"})
    return False


def _g7_scan_file(rel: str, path: Path, hits: dict[str, list[str]], *, check_timeout: bool = True) -> None:
    """对单个生产 Python 文件执行 Batch 3A 四项 AST 检查（WMI / timeout / tasklist+taskkill）。"""
    tree, doc_ids, err = _parse(path)
    if tree is None:
        hits["wmi"].append(f"{rel}: {err}")
        return

    mod_names, fn_names = _g7_collect_subproc_aliases(tree)

    # 构建子节点到最近外层函数名的映射，便于精确白名单校验（仅限函数级，不做整文件放行）
    enclosing_fn: dict[int, str] = {}

    def _bind_scope(node: ast.AST, cur_fn: str) -> None:
        enclosing_fn[id(node)] = cur_fn
        nxt_fn = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else cur_fn
        for child in ast.iter_child_nodes(node):
            _bind_scope(child, nxt_fn)

    _bind_scope(tree, "")

    for node in ast.walk(tree):
        ln = getattr(node, "lineno", 0)
        # 1. WMI COM / Win32_Process 零残留（跳过文档字符串）
        wmi_texts: list[str] = []
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            wmi_texts.append(node.value)
        elif isinstance(node, ast.Name):
            wmi_texts.append(node.id)
        elif isinstance(node, ast.Attribute):
            wmi_texts.append(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            wmi_texts.append(node.name)
        for txt in wmi_texts:
            if _G7_WMI_RE.search(txt):
                hits["wmi"].append(f"{rel}:{ln}: {txt[:80]}")

        # 2. subprocess.{run,check_output,call,check_call} 必须显式传非 None 的 timeout=
        if isinstance(node, ast.Call):
            if check_timeout:
                fn = node.func
                is_subproc = (
                    (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name)
                     and fn.value.id in mod_names and fn.attr in _G7_SUBPROC_FNS)
                    or (isinstance(fn, ast.Name) and fn.id in fn_names)
                )
                if is_subproc:
                    to_kw = next((kw for kw in node.keywords if kw.arg == "timeout"), None)
                    if to_kw is None or (isinstance(to_kw.value, ast.Constant) and to_kw.value.value is None):
                        hits["no_timeout"].append(f"{rel}:{ln}: subprocess call 缺少有效 timeout=")

            # 3a. 任何命令执行调用严禁传入 tasklist/taskkill（全仓无例外）
            if _g7_is_exec_call(node, mod_names, fn_names):
                for s in _g7_call_strings(node):
                    if _G7_TK_ANY_RE.search(s):
                        hits["bare_tk"].append(f"{rel}:{ln}: 命令调用含 {s[:60]!r}")

        # 3b. 非白名单函数内严禁出现 tasklist/taskkill 命令字面量（防止经 .bat / shell 旁路拼装）
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            if _G7_TK_CMD_RE.search(node.value):
                fn_name = enclosing_fn.get(id(node), "")
                if (rel, fn_name) not in _G7_TK_STRING_WHITELIST:
                    hits["bare_tk"].append(f"{rel}:{ln} ({fn_name or '<module>'}): {node.value[:60]!r}")


def _g7_check_preserved_guards(root: Path) -> None:
    """断言 procwatch.ShutdownGuardWatch（EvtSubscribe 1074/1075）、echofarm._kill_on_desktop 与 Win32_DeviceGuard 完好。"""
    pw_path = root / "relay" / "ark_relay" / "features" / "procwatch.py"
    require("G7: procwatch.py 存在", pw_path.is_file(), str(pw_path))
    pw_tree = _parse(pw_path)[0]
    guard_cls = next(
        (n for n in pw_tree.body if isinstance(n, ast.ClassDef) and n.name == "ShutdownGuardWatch"),
        None,
    )
    has_start_fn = any(
        isinstance(n, ast.FunctionDef) and n.name == "start_shutdown_guard"
        for n in pw_tree.body
    )
    guard_nodes = list(ast.walk(guard_cls)) if guard_cls is not None else []
    has_evt_subscribe = any((isinstance(s, ast.Attribute) and s.attr == "EvtSubscribe")
                            or (isinstance(s, ast.Name) and s.id == "EvtSubscribe") for s in guard_nodes)
    has_1074_1075 = any(isinstance(s, ast.Constant) and isinstance(s.value, str)
                        and "1074" in s.value and "1075" in s.value for s in guard_nodes)
    check("G7: procwatch.ShutdownGuardWatch 类与 start_shutdown_guard 函数完好",
          (guard_cls is not None, has_start_fn), (True, True))
    check("G7: ShutdownGuardWatch 保留原生 win32evtlog.EvtSubscribe 及 1074/1075 事件订阅",
          (has_evt_subscribe, has_1074_1075), (True, True))

    # 确认 echofarm._kill_on_desktop 仍存在（Session 1 反作弊旁路未误删）
    ef_tree = _parse(root / "relay" / "ark_relay" / "features" / "echofarm.py")[0]
    check("G7: echofarm._kill_on_desktop 反作弊 Session 1 终止路径完好保留",
          any(isinstance(n, ast.FunctionDef) and n.name == "_kill_on_desktop" for n in ast.walk(ef_tree)),
          True)

    # 确认 selfcheck.py Win32_DeviceGuard 虚拟化检查未误删
    sc_txt = (root / "relay" / "ark_relay" / "features" / "selfcheck.py").read_text(encoding="utf-8", errors="replace")
    check("G7: selfcheck.py Win32_DeviceGuard 虚拟化检查完好保留",
          "Win32_DeviceGuard" in sc_txt, True)


def _part_g7_batch3a_winproc_and_timeouts():
    """G7：Batch 3A AST 硬门禁——零 WMI COM、保留 EvtSubscribe 关机卫兵、全量 subprocess timeout=、全仓（含 scripts/mac/）零裸 tasklist/taskkill。"""
    root = _gate_root()
    hits: dict[str, list[str]] = {"wmi": [], "no_timeout": [], "bare_tk": []}
    prod_files = _g7_iter_prod_py(root)
    require("G7: 扫描到生产 Python 文件", len(prod_files) > 20, str(len(prod_files)))
    for rel, path in prod_files:
        _g7_scan_file(rel, path, hits)

    # 同步覆盖 scripts/mac/ 生产 Python 文件（严禁 WMI COM 与裸 tasklist/taskkill）
    for p in _iter_files(root / "scripts" / "mac", _G7_SKIP_DIRS, {".py"}):
        _g7_scan_file(p.relative_to(root).as_posix(), p, hits, check_timeout=False)

    # 同步检查 scripts/ 下非 Python 脚本不含 WbemScripting / winmgmts，
    # 且 scripts/mac/ 与 scripts/windows/ 生产脚本零裸 tasklist / taskkill（含内嵌 heredoc）
    for p in _iter_files(root / "scripts", _G7_SKIP_DIRS, {".sh", ".ps1", ".cmd", ".bat"}):
        rel = p.relative_to(root).as_posix()
        check_shell_tk = rel.startswith(("scripts/mac/", "scripts/windows/"))
        for idx, raw in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            st = raw.strip()
            if not st or st.startswith("#") or st.lower().startswith("rem "):
                continue
            if re.search(r"(?i)(WbemScripting|winmgmts)", raw):
                hits["wmi"].append(f"{rel}:{idx}: {st[:80]}")
            if check_shell_tk and _G7_TK_ANY_RE.search(raw):
                hits["bare_tk"].append(f"{rel}:{idx}: {st[:80]}")

    check("G7 AST: 全仓生产代码零 WbemScripting / winmgmts / Win32_Process", hits["wmi"], [])
    check("G7 AST: relay/ + packaging/ + scripts/windows/ 零缺 timeout= 的 subprocess 调用",
          hits["no_timeout"], [])
    check("G7 AST: 全仓生产代码（含 scripts/mac/）零裸 tasklist / taskkill 调用（仅显式白名单 echofarm._kill_on_desktop）",
          hits["bare_tk"], [])
    _g7_check_preserved_guards(root)


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_g1_d1010_shutdown,
        _part_g2_daily_whitelist_and_no_mute,
        _part_g3_boot_no_github,
        _part_g4_zero_hardcode_tool_gate,
        _part_g5_tiered_powercut_guard,
        _part_g6_d213_no_crypto_private_repos,
        _part_g7_batch3a_winproc_and_timeouts,
    ]))
