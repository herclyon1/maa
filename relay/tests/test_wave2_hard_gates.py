"""Wave-2 永久防复发硬门禁测试（只读扫描生产源码 relay/ark_relay/ 与 relay/boot_stages.py）。

守住 Wave-2 根治成果，防止下列 5 类已拔除的坏模式在后续迭代中回流：
1. 禁回归旧 AUTO-MAS v5.7 配置文件名（ScriptConfig.json / QueueConfig.json / PlanConfig.json）与 `def legacy(`；
2. 禁回归已拔除的后门/死兜底函数名（dedup_maa_task_queue / heal_maa_master /
   guard_maaend_protocol_space / _estop_stop_by_config_ids）；
3. 禁在生产代码字符串里出现直连海外域名 `cdn.jsdelivr.net` / `raw.githubusercontent.com`（注释与文档串除外）；
4. 禁直接往 `ConfigFile/` 写 `.bak` 备份文件（备份统一走 `ark_relay.core.config.backup_file`）；
5. 禁回归过期一次性试点 `#217`（`_OBS217_UNTIL`）或旧版 `TACET_BEFORE_3_7`。
"""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, require, run_parts, tmpdir

_SHARED = (check, fails, require, tmpdir)

RELAY = Path(__file__).resolve().parents[1]
PROD_PY_FILES = sorted(list((RELAY / "ark_relay").rglob("*.py")) + [RELAY / "boot_stages.py"])
PROD_TXT_FILES = sorted((RELAY / "ark_relay").rglob("*.py.txt"))


def _non_docstring_strings(tree: ast.AST) -> list[tuple[int, str]]:
    """提取 Python AST 中所有非 docstring 字符串常量（含 f-string 片段），跳过纯注释与模块/类/函数文档串。"""
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (node.body and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)):
                doc_ids.add(id(node.body[0].value))
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            out.append((node.lineno, node.value))
    return out


def _part_no_legacy_v57_config_or_def_legacy():
    """门禁 1：禁回归旧 ScriptConfig.json / QueueConfig.json / PlanConfig.json 读写与 def legacy(。"""
    legacy_cfgs = ("ScriptConfig.json", "QueueConfig.json", "PlanConfig.json")
    cfg_hits: list[str] = []
    def_hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "legacy":
                def_hits.append(f"{rel}:{node.lineno}")
        for lineno, text in _non_docstring_strings(tree):
            for cfg in legacy_cfgs:
                if cfg in text:
                    cfg_hits.append(f"{rel}:{lineno} ({cfg})")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if re.search(r"\bdef\s+legacy\s*\(", stripped):
                def_hits.append(f"{rel}:{lineno}")
            for cfg in legacy_cfgs:
                if cfg in stripped:
                    cfg_hits.append(f"{rel}:{lineno} ({cfg})")

    check("生产源码零旧版 v5.7 ScriptConfig/QueueConfig/PlanConfig.json 读写", cfg_hits, [])
    check("生产源码零 def legacy( 回流", def_hits, [])


def _part_no_removed_backdoors():
    """门禁 2：禁回归已拔除的后门/死兜底函数名。"""
    forbidden = frozenset({
        "dedup_maa_task_queue",
        "heal_maa_master",
        "guard_maaend_protocol_space",
        "_estop_stop_by_config_ids",
    })
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in forbidden:
                hits.append(f"{rel}:{node.lineno} def {node.name}")
            elif isinstance(node, ast.Name) and node.id in forbidden:
                hits.append(f"{rel}:{node.lineno} ref {node.id}")
            elif isinstance(node, ast.Attribute) and node.attr in forbidden:
                hits.append(f"{rel}:{node.lineno} attr {node.attr}")
        for lineno, text in _non_docstring_strings(tree):
            for name in forbidden:
                if name in text:
                    hits.append(f"{rel}:{lineno} str {name}")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            for name in forbidden:
                if name in line:
                    hits.append(f"{rel}:{lineno} {name}")

    check("生产源码零已拔除后门函数定义/引用", hits, [])


def _part_no_overseas_cdn_strings():
    """门禁 3：禁在生产代码字符串里出现直连海外域名 cdn.jsdelivr.net / raw.githubusercontent.com（注释与文档串除外）。"""
    domains = ("cdn.jsdelivr.net", "raw.githubusercontent.com")
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for lineno, text in _non_docstring_strings(tree):
            low = text.lower()
            for dom in domains:
                if dom in low:
                    hits.append(f"{rel}:{lineno} ({dom})")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            low = stripped.lower()
            for dom in domains:
                if dom in low:
                    hits.append(f"{rel}:{lineno} ({dom})")

    check("生产源码字符串零直连海外域名 cdn.jsdelivr.net / raw.githubusercontent.com", hits, [])


def _part_no_direct_bak_in_configfile():
    """门禁 4：禁直接往 ConfigFile/ 或配置目录旁路写 .bak 备份文件（备份统一走 config.backup_file 落入 state_dir/backups/）。"""
    # 允许名单：
    # - ark_relay/core/config.py：统一 backup_file() 实现（落入 state_dir/backups/<name>/，绝不在原目录）
    # - ark_relay/core/statestore.py：损坏 SQLite 数据库隔离迁移（落入 state_dir，非 ConfigFile）
    allowed_bak_files = frozenset({
        "ark_relay/core/config.py",
        "ark_relay/core/statestore.py",
    })
    # 只拦截以 .bak 结尾或带路径后缀的备份文件名，不误杀 MaaFW/MAA 只读轮转日志（maafw.bak.*.log / asst.bak.log）
    bak_suffix_pat = re.compile(r"\.bak(?:$|[-_.\d]*$)", re.I)
    direct_bak_pat = re.compile(r"""(?:with_suffix\s*\(\s*["'][^"']*\.bak|\.bak["']\s*\))""", re.I)
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        if rel in allowed_bak_files:
            continue
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for lineno, text in _non_docstring_strings(tree):
            if ".bak" in text.lower() and bak_suffix_pat.search(text.strip()):
                hits.append(f"{rel}:{lineno} str={text!r}")
        for lineno, line in enumerate(src.splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            if direct_bak_pat.search(line):
                hits.append(f"{rel}:{lineno} direct-bak")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if direct_bak_pat.search(stripped):
                hits.append(f"{rel}:{lineno}")

    check("生产源码禁止绕过 config.backup_file 直接在 ConfigFile/ 或旁路生成 .bak 备份", hits, [])


def _part_no_expired_pilots_or_old_tacet():
    """门禁 5：禁出现未登记的过期一次性试点 #217（_OBS217_UNTIL / obs217）或旧版 TACET_BEFORE_3_7。"""
    expired_tokens = ("_OBS217_UNTIL", "obs217", "TACET_BEFORE_3_7")
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(tok.lower() in node.name.lower() for tok in expired_tokens):
                    hits.append(f"{rel}:{node.lineno} def {node.name}")
            elif isinstance(node, ast.Name):
                if any(tok.lower() in node.id.lower() for tok in expired_tokens):
                    hits.append(f"{rel}:{node.lineno} name {node.id}")
            elif isinstance(node, ast.Attribute):
                if any(tok.lower() in node.attr.lower() for tok in expired_tokens):
                    hits.append(f"{rel}:{node.lineno} attr {node.attr}")
        for lineno, text in _non_docstring_strings(tree):
            low = text.lower()
            for tok in expired_tokens:
                if tok.lower() in low:
                    hits.append(f"{rel}:{lineno} str {tok}")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            low = stripped.lower()
            for tok in expired_tokens:
                if tok.lower() in low:
                    hits.append(f"{rel}:{lineno} {tok}")

    check("生产源码零过期 #217 试点（_OBS217_UNTIL / obs217）与旧版 TACET_BEFORE_3_7", hits, [])


def _part_alarm_hold_cas_and_redteam_gates():
    """门禁 6：禁裸调 clear_alarm_hold + 零 mock 真盘/线程防回流（内存锁保留、读锁失败不虚报、事件防抖、Win32句柄锁）。"""
    import logging
    import threading
    import time
    import types
    from datetime import datetime

    bare_calls: list[str] = []
    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if name != "clear_alarm_hold":
                continue
            kw_names = {k.arg for k in node.keywords if k.arg}
            has_cas = ("expected_at" in kw_names) or ("expected_created_at" in kw_names)
            has_corrupt_only = any(
                k.arg == "corrupt_only" and isinstance(k.value, ast.Constant) and k.value.value is True
                for k in node.keywords
            )
            if not (has_cas or has_corrupt_only):
                bare_calls.append(f"{rel}:{node.lineno}")
    check("生产源码禁止裸调 clear_alarm_hold()（必须带 expected_* CAS 或 corrupt_only=True）", bare_calls, [])

    if str(RELAY) not in sys.path:
        sys.path.insert(0, str(RELAY))
    import boot_stages
    from ark_relay.core import texts, winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes, procwatch

    sd = Path(tmp := __import__("tempfile").mkdtemp(prefix="w2-redteam-"))
    try:
        now = datetime.now(tz=SERVER_TZ)
        # 6a. corrupt_only=True clears corrupt disk entry WITHOUT wiping active in-memory boot alarm hold
        modes.set_memory_alarm_hold(sd, "写盘失败留机", now=now)
        StateStore(sd).set("modes", "alarm_hold", {"until": "坏掉的值"})
        ok_c, _ = modes.clear_alarm_hold(sd, corrupt_only=True)
        check("corrupt_only=True 清理损坏盘锁时绝不误清内存级故障留机锁",
              (ok_c, modes.alarm_hold_raw(sd), bool(modes.alarm_hold_info(sd, now=now))),
              (True, None, True))
        modes.clear_memory_alarm_hold(sd)

        # 6b. boot_stages read error & clear error send truthful plain-Chinese wording (never fake 已强制清理)
        sent: list[tuple[str, str]] = []
        notifier = types.SimpleNamespace(send=lambda title, body, **_k: sent.append((title, body)) or [])
        real_raw = modes.alarm_hold_raw
        modes._BOOT_HOLD_SNAP = {"_read_error": "OSError: locked"}
        try:
            modes.alarm_hold_raw = lambda _sd: (_ for _ in ()).throw(OSError("still locked"))
            boot_stages.audit_boot_alarm_hold(
                types.SimpleNamespace(state_dir=sd), notifier,
                logging.getLogger("ark.test_wave2_hard_gates"),
            )
        finally:
            modes.alarm_hold_raw = real_raw
            modes._BOOT_HOLD_SNAP = None
        body = sent[-1][1] if sent else ""
        check("开机读锁失败告警绝不虚报「已强制清理」且文案过 texts.plain()",
              (bool(sent), "保留原锁未清理" in body, "已强制清理" not in body, texts.plain(body)),
              (True, True, True, []))

        # 6c. _EventProcessSource burst debounce: rapid wake storm coalesces instead of spinning snapshot
        outer_stop = threading.Event()
        scans: list[float] = []

        def fake_snap():
            scans.append(time.monotonic())
            return winproc.ProcState.GONE, []

        src = procwatch._EventProcessSource.__new__(procwatch._EventProcessSource)
        src._outer_stop = outer_stop
        src._local_stop = threading.Event()
        src._wake = threading.Event()
        src._snapshot_fn = fake_snap
        src._targets = {"python.exe"}
        src._min_interval = 0.25
        src._last_scan = 0.0
        src._seen = set()
        src._watch_dirs = []
        src._watchers_started = 0

        res: list = []
        t = threading.Thread(target=lambda: res.append(src.wait()), daemon=True)
        t.start()
        for _ in range(30):
            src._wake.set()
            time.sleep(0.002)
        time.sleep(0.06)
        outer_stop.set()
        src._local_stop.set()
        src._wake.set()
        t.join(timeout=2.0)
        check("_EventProcessSource 高频事件风暴防抖生效（30 次连发仅扫 ≤2 次且瞬间退出）",
              (not t.is_alive(), res, 1 <= len(scans) <= 2),
              (True, ["stop"], True))

        # 6d. watch.py 已彻底统一为 watchdog 单路径，不再保留 pre-watchdog _windows/_kqueue 兜底
        watch_src = (RELAY / "ark_relay" / "core" / "watch.py").read_text(encoding="utf-8")
        check("watch.py 统一走 watchdog 事件监听，零 pre-watchdog _windows/_kqueue 兜底",
              ("def _windows(" in watch_src, "def _kqueue(" in watch_src), (False, False))
    finally:
        __import__("shutil").rmtree(tmp, ignore_errors=True)


def _part_no_false_alarm_hold():
    """门禁 7：真实 ErrorKindAlert + Notifier + StateStore 验证可兜底退化不误报不锁关机，no_hold 报群不锁关机，真故障照锁。"""
    import logging
    import shutil
    import time
    import types
    if str(RELAY) not in sys.path:
        sys.path.insert(0, str(RELAY))
    from ark_relay.core import config, notify
    from ark_relay.features import errwatch, modes, stagegate

    sd = Path(tmpdir())
    sent: list[str] = []
    ark_log = logging.getLogger("ark")
    test_log = logging.getLogger("ark.test_no_hold")
    orig_ark_level = ark_log.level
    orig_blackout = modes.in_preboot_blackout
    orig_said = set(stagegate._live_said)

    records: list[logging.LogRecord] = []

    class _Grab(logging.Handler):
        def emit(self, record):
            records.append(record)

    grab = _Grab(level=logging.INFO)
    cfg = config.Config(state_dir=sd)
    n = notify.Notifier(cfg)
    n.wecom = types.SimpleNamespace(enabled=False)
    n.serverchan = types.SimpleNamespace(enabled=False)
    n.wecom_bot = types.SimpleNamespace(enabled=True, send_text=lambda text: sent.append(text))
    n._alerts = types.SimpleNamespace(copy=lambda *a, **k: None)
    n._mac = types.SimpleNamespace(push=lambda *a, **k: None)

    h = errwatch.ErrorKindAlert(n, state_dir=sd, known={}, pace=0.0, retry=(0.01,))
    try:
        modes.in_preboot_blackout = lambda _dt: False
        stagegate._live_said.clear()
        ark_log.setLevel(logging.INFO)
        ark_log.addHandler(grab)
        ark_log.addHandler(h)

        # 7a. stagegate._live_fallback emits INFO only: 0 group pushes, 0 alarm_hold
        stagegate._live_fallback("连接被拒")
        time.sleep(0.05)
        sg_levels = [r.levelno for r in records if r.name == "ark.stagegate"]
        check("stagegate._live_fallback 仅记 INFO，零群推且零留机锁",
              (sg_levels, len(sent), modes.alarm_hold_raw(sd)),
              ([logging.INFO], 0, None))

        # 7b. D210 warning with extra=errwatch.no_hold(): pushes to group, 0 alarm_hold
        test_log.warning("可兜底退化验证", extra=errwatch.no_hold())
        deadline = time.monotonic() + 3.0
        while len(sent) < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        check("errwatch.no_hold() 照常推群告警，但不挂 12 小时留机锁",
              (len(sent), "退化验证" in sent[0] if sent else False, modes.alarm_hold_raw(sd)),
              (1, True, None))

        # 7c. genuine warning without no_hold(): pushes to group AND sets alarm_hold
        test_log.warning("真故障必须留机验证")
        deadline = time.monotonic() + 3.0
        while len(sent) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        check("未传 no_hold() 的真实故障 WARNING 照常推群并触发留机锁",
              (len(sent), "真故障必须留机验证" in sent[1] if len(sent) >= 2 else False,
               modes.alarm_hold_raw(sd) is not None),
              (2, True, True))
    finally:
        ark_log.removeHandler(h)
        ark_log.removeHandler(grab)
        ark_log.setLevel(orig_ark_level)
        h.close()
        modes.in_preboot_blackout = orig_blackout
        stagegate._live_said.clear()
        stagegate._live_said.update(orig_said)
        modes.clear_memory_alarm_hold(sd)
        shutil.rmtree(sd, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_no_legacy_v57_config_or_def_legacy,
        _part_no_removed_backdoors,
        _part_no_overseas_cdn_strings,
        _part_no_direct_bak_in_configfile,
        _part_no_expired_pilots_or_old_tacet,
        _part_alarm_hold_cas_and_redteam_gates,
        _part_no_false_alarm_hold,
    ]))
