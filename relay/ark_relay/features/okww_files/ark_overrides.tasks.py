"""中继给 OK-WW 的覆盖层（单文件落盘 `ok_tasks/ark_overrides.py`，不改任何上游源码）。

ok-script 在 `custom_tasks: True` 时会自动扫描并执行工作目录下 `ok_tasks/` 中的 `.py` 文件，
且仅执行包含至少一个顶层类的文件（因此下方 `_Marker` 虽是空类但不可删除；它不继承 `BaseTask`，
绝不会向 `onetime_tasks` 注册新任务，确保 `-t 1 -e` 下标零偏移）。

本文件在仓库内按业务拆分为 `okww_files/parts/*.py.txt`，由 `okww_overlay.py` 安装期确定性组装为
单一原子文件。所有覆盖点均先过结构契约＋参数签名探针校验，再重绑到上游类上；每次启动将生效、
跳过、适配明细连同当前文件 `overlay_sha` 与 `written_ts` 原子写入 `ark-okww-overlay.json`。
"""
import ast
import hashlib
import inspect
import json
import os
import pathlib
import re
import sys
import tempfile
import textwrap
import time
import traceback

_OS = os

# 下方覆盖函数会在 OK-WW 进程内读取这些模块级全局符号。这里先给占位值，等 _install_hooks()
# 运行时再绑定到 OK-WW 的真实类，避免仓库单测在脱离 OK-WW 环境执行本文件时报错。
logger = None
TaskDisabledException = Exception
CharRevivedException = Exception
WWOneTimeTask = None
# 周本/刷声骸失败收尾专用内部异常，安装期动态继承 OK-WW 的 TaskDisabledException（见 _install_hooks）。
_ArkStop = Exception
# FarmEchoTask.run 判定本趟失败时写入日志的前缀，随后抛出 ArkStopped。
FAILED_MARK = "这一趟按失败结束："
# 读不出、认不出时跳过这一次（不按失败）写日志用的前缀。
SKIP_MARK = "这一趟跳过："

REPORT = r"C:\ProgramData\ark-okww-overlay.json"
NO_CLAIM = "C:/ProgramData/ark-okww-farm.no-claim"

_applied: "list[str]" = []
_skipped: "list[dict]" = []
_adapted: "list[dict]" = []

# 6 处替换型覆盖的结构契约表（彻底取代全文源码 SHA 死盯）：
# - required_methods：运行期在目标类上必须存在且可调用的支撑方法；
# - src_methods：位于 OK-WW 自有 src/ 源码树内的支撑方法（供中继开跑前静态探针核对）；
# - params：上游目标方法应兼容的形参列表（与 _sig_mismatch 联动校验）；
# - adapt：True 表示坐标/参数微调时优先自动适配（如 find_nest 识字区上沿），结构破坏仍硬跳过。
_CONTRACTS = {
    "FarmEchoTask.click_team_challenge": {
        "required_methods": (
            "wait_click_feature",
            "wait_feature",
            "find_one",
            "ocr",
            "box_of_screen",
            "in_team_and_world",
        ),
        "src_methods": ("in_team_and_world",),
        "params": ("self",),
        "adapt": False,
    },
    "BaseWWTask.get_stamina": {
        "required_methods": ("wait_ocr", "info_set", "sleep", "screenshot"),
        "src_methods": (),
        "params": ("self",),
        "adapt": False,
    },
    "DailyTask.get_total_daily_points": {
        "required_methods": ("ocr", "info_set"),
        "src_methods": (),
        "params": ("self",),
        "adapt": False,
    },
    "DailyTask.claim_daily": {
        "required_methods": (
            "openF2Book",
            "find_one",
            "box_of_screen",
            "click",
            "click_relative",
            "ocr",
            "ensure_main",
            "info_set",
        ),
        "src_methods": ("openF2Book", "ensure_main"),
        "params": ("self",),
        "adapt": False,
    },
    "DailyTask.claim_battle_pass": {
        "required_methods": (
            "send_key_down",
            "send_key_up",
            "click_relative",
            "click",
            "wait_ocr",
            "ensure_main",
        ),
        "src_methods": ("ensure_main",),
        "params": ("self",),
        "adapt": False,
    },
    "NightmareNestTask.find_nest": {
        "required_methods": (
            "_make_nest_cache_key",
            "ocr",
            "width_of_screen",
            "sleep",
            "log_info",
            "log_error",
        ),
        "src_methods": ("_make_nest_cache_key",),
        "params": ("self",),
        "adapt": True,
    },
}


def _params_to_signature(expected_params) -> inspect.Signature:
    """将契约参数元组（如 ('self',) 或 ('self', '*args', '**kw')）转为标准 inspect.Signature。"""
    P = inspect.Parameter
    params = []
    seen_star = False
    for raw in expected_params:
        if raw == "/":
            params = [
                p.replace(kind=P.POSITIONAL_ONLY) if p.kind == P.POSITIONAL_OR_KEYWORD else p
                for p in params
            ]
        elif raw == "*":
            seen_star = True
        elif raw.startswith("**"):
            params.append(P(raw[2:] or "kw", P.VAR_KEYWORD))
        elif raw.startswith("*"):
            params.append(P(raw[1:] or "args", P.VAR_POSITIONAL))
            seen_star = True
        else:
            kind = P.KEYWORD_ONLY if seen_star else P.POSITIONAL_OR_KEYWORD
            params.append(P(raw, kind))
    return inspect.Signature(params)


def check_sig_compat(up_sig: inspect.Signature, ours_sig: inspect.Signature, *, reverse: bool = False) -> str:
    """统一签名兼容校验引擎（与 `okww_overlay.py` 完全一致，覆盖全部 5 种参数形态）。

    判定 `ours_sig` 能否安全承接 `up_sig` 全部合法调用且不发生跨下标错位绑定：
    1. 位置参数上限；2. 关键字允许集；3. 位置与关键字冲突；4. 必填参数保底满足。
    兼容返回空串；不兼容返回纯中文原因（绝不夹带英文标识符）。
    """
    P = inspect.Parameter
    PO, PK, VP, KO, VK = (
        P.POSITIONAL_ONLY,
        P.POSITIONAL_OR_KEYWORD,
        P.VAR_POSITIONAL,
        P.KEYWORD_ONLY,
        P.VAR_KEYWORD,
    )
    up = list(up_sig.parameters.values())
    ours = list(ours_sig.parameters.values())
    up_pos = [p for p in up if p.kind in (PO, PK)]
    ours_pos = [p for p in ours if p.kind in (PO, PK)]
    up_star = next((p for p in up if p.kind == VP), None)
    ours_star = next((p for p in ours if p.kind == VP), None)
    up_kw = next((p for p in up if p.kind == VK), None)
    ours_kw = next((p for p in ours if p.kind == VK), None)

    up_pos_pk = {p.name: (i, p) for i, p in enumerate(up_pos) if p.kind == PK}
    up_kwonly = {p.name: p for p in up if p.kind == KO}
    up_kw_accept = {p.name for p in up if p.kind in (PK, KO)}
    ours_kw_accept = {p.name for p in ours if p.kind in (PK, KO)}
    n_min_up = sum(1 for p in up_pos if p.kind == PO and p.default is P.empty)

    gaps = []

    def add(msg):
        if msg not in gaps:
            gaps.append(msg)

    if up_star is not None and ours_star is None:
        add("缺少可变位置参数" if reverse else "不收可变位置参数")
    elif up_star is None and ours_star is None and len(up_pos) > len(ours_pos):
        add("缺少位置参数" if reverse else "位置参数数量不够")

    if up_kw is not None and ours_kw is None:
        add("缺少可变关键字参数" if reverse else "不收可变关键字参数")
    elif up_kw is None and ours_kw is None:
        if any(name not in ours_kw_accept for name in up_kw_accept):
            add("缺少按名字传的参数" if reverse else "有按名字传的参数接不住")

    for j, q in enumerate(ours_pos):
        if q.kind != PK:
            continue
        x = q.name
        if x in up_pos_pk:
            i, _ = up_pos_pk[x]
            if j != i:
                add("位置参数和按名字传参顺序冲突")
        elif x in up_kwonly:
            if up_star is not None or j < len(up_pos):
                add("位置参数和按名字传参顺序冲突")
        elif up_kw is not None and (up_star is not None or j < len(up_pos)):
            add("位置参数和按名字传参顺序冲突")

    req_msg = "多出了契约未约定的必填参数" if reverse else "要求了上游可不传的必填参数"
    for j, q in enumerate(ours_pos):
        if q.default is not P.empty:
            continue
        if q.kind == PO:
            if j >= n_min_up:
                add(req_msg)
        else:
            x = q.name
            ok_by_po = j < n_min_up
            ok_by_ko = x in up_kwonly and up_kwonly[x].default is P.empty
            ok_by_pk = x in up_pos_pk and up_pos_pk[x][1].default is P.empty and j <= up_pos_pk[x][0]
            if not (ok_by_po or ok_by_ko or ok_by_pk):
                add(req_msg)

    for q in ours:
        if q.kind == KO and q.default is P.empty:
            if not (q.name in up_kwonly and up_kwonly[q.name].default is P.empty):
                add(req_msg)

    return f"上游参数变了（{'；'.join(gaps)}）" if gaps else ""


def _sig_mismatch(old, fn) -> str:
    """校验我们的覆盖函数 `fn` 能否安全承接上游 `old` 的全部合法调用；兼容返空串，否则返纯中文原因。"""
    try:
        up_sig = inspect.signature(old)
        ours_sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return ""
    return check_sig_compat(up_sig, ours_sig)


def _contract_params_mismatch(old, expected_params) -> str:
    """通过统一签名引擎按契约 `params` 双向核验上游签名（与静态探针 100% 对齐）。"""
    try:
        up_sig = inspect.signature(old)
    except (TypeError, ValueError):
        return ""
    contract_sig = _params_to_signature(tuple(expected_params))
    if why := check_sig_compat(up_sig, contract_sig):
        return why
    return check_sig_compat(contract_sig, up_sig, reverse=True)


def _probe_contract_hooks(cls, contract, old=None) -> str:
    """检查目标类是否满足结构契约中的必调支撑方法与参数契约；通过返回空串，缺失则返回纯中文原因。"""
    if not contract:
        return ""
    if callable(contract):
        return str(contract(cls) or "")
    spec = _CONTRACTS.get(contract) if isinstance(contract, str) else contract
    if not isinstance(spec, dict):
        return "未登记的契约定义"
    if old is not None and "params" in spec:
        if why := _contract_params_mismatch(old, spec["params"]):
            return why
    missing = [m for m in spec.get("required_methods", ()) if not callable(getattr(cls, m, None))]
    if missing:
        return f"上游结构契约不满足：缺少必调支撑方法（共 {len(missing)} 个）"
    return ""


def override(cls, name, *, contract=None, adapt=False):
    """在通过存在性、可调用性、参数签名与结构契约探针校验后，将方法重绑到 `cls.name`。

    - 普通包装器（`contract=None`）：校验目标类、目标方法存在且可调用、参数签名兼容；
    - 替换型覆盖（`contract=...`）：额外校验 `_CONTRACTS` 中登记的必调支撑方法与参数契约全部满足；
      不再比对方法体全文 SHA，上游加注释、改空行、包 `self.tr()` 或微调无关实现均 0 误报；
    - 任意一项硬契约不满足均明确记入 `_skipped`，绝不静默失效。
    """
    _ = adapt

    def wrap(fn):
        label = f"{getattr(cls, '__name__', cls)}.{name}"
        if not isinstance(cls, type):
            _skipped.append({"what": label, "why": "目标不是类，无法挂载覆盖"})
            return fn
        old = getattr(cls, name, None)
        if old is None:
            _skipped.append({"what": label, "why": "上游没有这个方法了（改名或删了）"})
            return fn
        if not callable(old):
            _skipped.append({"what": label, "why": "上游同名属性不再是可调用方法"})
            return fn
        if why := getattr(fn, "_ark_refused", ""):
            # 覆盖函数自身在安装期已探明无法安全工作（见 refuse()）。
            _skipped.append({"what": label, "why": why})
            return fn
        if why := _sig_mismatch(old, fn):
            _skipped.append({"what": label, "why": why})
            return fn
        if contract is not None:
            if why := _probe_contract_hooks(cls, contract, old=old):
                _skipped.append({"what": label, "why": why})
                return fn
        setattr(cls, name, fn)
        _applied.append(label)
        return fn
    return wrap


def refuse(why):
    """叠在 @override 下方：若安装期动态探测失败（`why` 非空），直接拒绑并记入 `_skipped`。"""
    def mark(fn):
        fn._ark_refused = why
        return fn
    return mark


def farming_echoes() -> bool:
    """中继当前是否在跑纯刷 4C 声骸模式（不领周本奖励、不花波片）。"""
    return os.path.exists(NO_CLAIM)


class ArkStopped(Exception):
    """周本或刷声骸因异常主动按失败结束时抛出的异常（区别于跳过型的 TaskDisabledException）。"""


def _end_failed(task, why):
    """让当前 FarmEchoTask 立即按失败结束且不再对画面乱点（波片不足请走 _skip_short）。"""
    task._ark_failed = why
    raise _ArkStop()


def _skip_short(task):
    """波片连备用体力都不够领一次周本时按跳过结束，避免 AUTO-MAS 短间隔无意义重试。"""
    raise _ArkStop()


def _skip_round(task, shot, msg):
    """读不出、认不出时：截图、写一行（不报群），结束这一次（周本这一趟），不按失败停整个任务。
    用户 11-30 08:27：第一优先是正常运行，不要怕这怕那把正常流程拦死。点没点取消由调用方先做好。"""
    _shot(task, shot)
    task.log_info(SKIP_MARK + msg)
    raise _ArkStop()


def _stop(task, shot, msg):
    """遇到不认识的画面或读数：截图留证、报错通知、立即按失败停机，绝不瞎猜乱点。"""
    _shot(task, shot)
    task.log_error(msg, notify=True)
    _end_failed(task, msg)


class _Marker:
    """ok-script 仅执行定义有顶层类的文件；此类不继承 BaseTask，确保 onetime_tasks 零偏移。"""


def _screen_read(task):
    """整屏 OCR 一次，返回 (boxes, 拼接文本)；失败时返回 ([], 错误描述)。"""
    try:
        found = task.ocr(box=task.box_of_screen(0.0, 0.0, 1.0, 1.0)) or []
    except Exception as exc:
        return [], f"读不出（{exc!r}）"
    return found, " ".join(str(b) for b in found)


def _screen_text(task) -> str:
    return _screen_read(task)[1]


# 账号在别处登录被顶下线时的识别前缀与正则，供中继 outcome.py 还原真实失败原因。
KICKED_LINE = "鸣潮账号在别处登录，游戏被顶下线："
_KICKED_TEXT = re.compile(r"别处登[录陆]|其他设备登[录陆]")


def _say_if_kicked(task, where) -> bool:
    """抓取最新帧整屏识别，若出现「账号在别处登录」则记一行 KICKED_LINE（每趟至多记一次）。"""
    if getattr(task, "_ark_kicked", False):
        return True

    def stop(exc):
        return TaskDisabledException is not Exception and isinstance(exc, TaskDisabledException)

    try:
        task.next_frame()
    except Exception as exc:  # noqa: BLE001 - 抓不到新帧仍尝试读手里这帧
        if stop(exc):
            raise
    try:
        found = task.ocr(box=task.box_of_screen(0.0, 0.0, 1.0, 1.0)) or []
    except Exception as exc:  # noqa: BLE001 - 读字异常不当成被顶下线
        if stop(exc):
            raise
        return False
    said = _names(found)
    if not _KICKED_TEXT.search(re.sub(r"[\s|]+", "", said)):
        return False
    try:
        task._ark_kicked = True
    except Exception:  # noqa: BLE001
        pass
    task.log_info(f"{KICKED_LINE}{where}屏幕上读到：{said[:200]}")
    return True


def _names(found) -> str:
    """只拼每个 OCR 框的文本名（去掉坐标噪声），让一整屏可读信息放进单行日志。"""
    return " | ".join(str(getattr(b, "name", b)).strip() for b in found)[:3000]


_CLAIM_COST = 60       # 单次领奖消耗 60 点结晶波片
_WAVE_READ = re.compile(r"(\d{1,3})\s*/\s*240\+?")
_DIGITS = re.compile(r"\d{1,3}")


def _waveplates(task, found):
    """从整屏 OCR 顶栏（前 10% 高度）读取 (当前波片, 备用体力)，读不到返回 None。"""
    try:
        top = task.height_of_screen(0.1)
        strip = [(str(getattr(b, "name", b)).strip(), b) for b in found if b.y < top]
        cur = next(((b, int(m.group(1))) for n, b in strip if (m := _WAVE_READ.fullmatch(n))), None)
        if cur is None:
            return None, None
        left = [(b.x, int(n)) for n, b in strip if b.x < cur[0].x and _DIGITS.fullmatch(n)]
        return cur[1], (max(left)[1] if left else None)
    except Exception:  # noqa: BLE001 - 顶栏结构异常视作未读到，由调用方停机
        return None, None


_TOPUP_REREADS = 3     # 补充框弹出后、点它之前，在框上重读顶栏备用体力几次


def _topup_takes_backup(task, where) -> bool:
    """补充框（gem_add_stamina）弹出后、点 (0.70, 0.71) 之前调用：框上明确读到备用体力 > 0 才返回 True。

    游戏这个框有备用体力时默认选中备用体力；备用体力为 0 时同一个框换成结晶溶剂、星声，
    (0.70, 0.71) 点下去就花掉（10-12 15:29、15:31 备用 0，两次都这样花了结晶溶剂；10-12 11:45:02 那个框
    整屏读到「补充结晶波片 / 请选择补充方式 / 19 / 15652 / 提取等量结晶单质」，字面上和备用体力框分不开）。
    能分开两种框的只有顶栏的备用体力数，所以在框上重读它：读到 0 或读不出都不点。
    """
    found, text = [], ""
    wave = spare = None
    for look in range(_TOPUP_REREADS):
        if look:
            task.sleep(0.5)
        found, text = _screen_read(task)
        wave, spare = _waveplates(task, found)
        if spare is not None:
            break
    task.log_info(f"{where}补充框上读到波片 {wave}/240，备用 {spare}。整屏读到 {text[:300]}")
    return spare is not None and spare > 0


def _shot(task, name):
    try:
        task.screenshot(name)
    except Exception:
        pass


# === [okww_files/parts/weekly_boss.py.txt] ===
# -- 4C 声骸拾取：识别掉落弹窗的主词条与套装徽章 -----------------------------------
# 主词条匹配采用去非汉字后全串精确匹配，避免局部误识导致误停。
ECHO_STATS = ("暴击伤害", "暴击", "治疗效果加成", "攻击", "生命", "防御")
ECHO_CARD_BOX = (0.091, 0.488, 0.220, 0.565)
ECHO_STAT_ROW = (0.516, 0.540)
_TOAST_STEP, _TOAST_LOOKS = 0.3, 10
ECHO_DROP_LINE = "刷声骸掉落："

# 1920x1080 下拾取提示卡片左侧 15x15 套装徽章模板（由 scripts/mac/echo-set-badges.py 生成）。
ECHO_SET_BADGES = {
    "长路启航之星": "AAAAlEcw/35V0mdGfT4rTCUaSCMYSCIXSCMYTCQZfT4r0mdG/35VlEgwAAAAkkcw/35VrVY7RR4TNhQKSSQZSSQZSSUaSSQZSSUaNxULRB0RrVY7/39Vk0cw/35UrVY7MBAGWzsxeVxUQBkOQx0SoIyGTCkePBQIdVhPYUI6Lw8GrVU6/35V02hHPxcLemBY7OfmzcPByr+8TyshoI2HUS8kva+szsTB7urpiHFqPhYK02hHdTQgUzYu/Pn4oo+KmIN9t6ik4dzZdVlQ2NDNvK6qmIN9nIiB//7+YkhAcTEdQBcKxru3uKqlxLi0////zsXBzcPAcFNKxbq2zMG+////zcPAsaGc1c3KRBwQPxgN0MbDqJeR29TS////////4NrYa01E1c3K////////5N7dopCL29TSRB8UQx0SVzUr3NXTl4J8y8G+saKdg2pjTCcdgWdgrJuWzsTBlH544tzbYkM5QRoPSiYbPhcMZ0g/2NDOlYB59PLx39jWaUtC1s3L+fj4lYB52dLQeFxUPBQISiYcSyQZSyccOxMHdVpRyr+8o5CK0cfFZ0hAyb67p5SPyL26g2pjOREFSycdSyQZfDwpPx8VTikeOREFfGFava+r5N/d1MzK5d/evrGtiXFqOBAETikdQB8VfDwp0GVESiQYRiIXTSgdOxMHd1tU9fPz1czK+Pf3hGtjOhIGTSgdRiIXSiQY0GRE/35Vq1M4OhwTRiIXTikdOhMGdFhQ3NXTgWhhOREFTigdRiIYOhwTq1M4/35Vk0cw/39Vq1M4SiQZQB8VSiUaQRsQpZOOSiYbRyMYQB8WSiQZq1M4/39Vk0cwAAAAlEgw/35V0GVEezwpSyQZSSQaYEA2SyccSyQZezwp0GVE/35VlEgwAAAA",
    "斑驳粉饰之沫": "AAAAlEcw/35V0WVEfD0qTigdSCIYRiAVRyEWTiccfT4r0WVE/35VlEgwAAAAkkcw/39Vq1M4TCYbPRwSORIGRiAVUzEnSyccOxQIOBYMTCccq1M4/39Vk0cw/35Vq1M3PB8WQBoPUi4jr56a4NrYoIyH2NDOyL26a0tCOxQJPB8Xq1M4/35V0GVDTCYbQBsQXz406+blw7azdVlQel9XclZNpJGM9fLyiXFpOxQJTCcc0GRDezwpQCAWRyEV5uHgpJGMSCMYWDYsiHBpYUE4TiofcVVM+vn5bExDORcMfT4rTiccMggAo5CL2dHOSSUaXz81OxQJtqejUzEnUCwhTishoo+K2dLQNw4DSiIXRiEWdlpS////mYV/WzowUzAmk313////vK+rVTIoXz41bVBH////pZONSCMYZkY9o5CKrZyXgWhggmhhoo+K9/b2////////uqyohW1le2FZpZONsKCbeFxURSAVQBoOvK6qjndwUC0iRR8UXTwy8/DviHBpOBAEVjQpaElAzMK/WTctPhgMTygdPRYKinJr7+vqUC0iZEU7RyEWqJeRVzUqXT0zSyccwLSwxbq2OhMHTykefDwpQiEYPxYKy8G+yr+8TyshUCwiiG9oXDsxSiUamIN98u/uVjEnPRsRfT0q0GVESyUaRSAVSiUZy8G9497cn4uFhWxllH53zsTB6OPhZkY8PhgNTCYb0GRE/35Vq1M4Ox4VRSAVQhoOgmhhw7e0moZ/wraynYmDTikePxkOPB8Wq1M3/35Vk0cw/39Vq1M4SyUaQSEXPRUKOhIGRyIXPBUJOhIGPh0TTCYbq1M3/39Vk0cwAAAAlEgw/35V0GVEezwpTiccSyYbSSMYSiYbTigdfD0p0GVE/35VlEgwAAAA",
    "听唤语义之愿": "AAAANJxvXP/EStudK39bHVE7G044VnxsG044HVI7K4BbStudXP/ENZxvAAAANJtuXf/HPbaDG044HEg1DUMsKFhD2+PgKFhDDUMsHEg1G044PbaDXf/HNJtuXP/EPbiDFkEuG0w3DkYuKFhDprqx////prqxKFhED0YuG0w3FkEuPbiDXP/EStycGk44G0w3D0Yuf5yP/f7+3eThtsa/3OTg/Pz8gJyQD0YuG0w3Gk44StycK39bHEg1DkUtfZqN////b4+BSnNiVnxrUHhndpSH////fZqODkUtHEg1K39bHVE7EkYwI1Q/////dZSHTHRjYIN0Ml9LYoV2jaebepeL////I1Q+EUYvHVE7Gk03Gk03j6ie5+3rRm9dY4Z3Bz4mFko0CUAoXIBxVXtr5evplKuhHVA6GUw2UHhn1t/b////wc/JWn9vQmxZEUYvIVI9FkozMmBMX4NzwtDK////3eXhWX5uHlA7M2FNnbOp7fHvQmxadJOFE0gxEUYvCD8nXIBwVXtr6+/toLatN2RQH1E7G1A5D0QtGEw1+Pr5hqGVbo+BeZaKPmlWYIN1THRijKWa+fr6GEw1DkMsG1A5K39bHEk1D0cvZYd4////iqSZSnJhYIN0VHpqjqec////ZYd5D0cvHEk1K39bStycGk44HE04DkUtYoR17fHv8fTzz9rV7/Px7PDuYoV2DkUtHE04Gk44StycXP/EPbiEFkEuHE04EEcvFEgxk6uh////k6uhFEgxEEcvHE04FkEuPbiEXP/ENJtuXf/HPbaDGk44HEg1EUYvK1pG3+bjK1pGEUYvHEg1Gk44PbaDXf/HNJtuAAAANJxvXP/EStudKn9bHFE6G044XoNzG044HFE6K39bStudXP/ENZxvAAAA",
    "雪落无声之愿": "AQMELnaoN6/+Yrv6wuX++Pz/////////////+Pz/wuX+Yrv6N6/+LnaoAQMELXWnOrP/jc379vv////+////7u7udHR07+/v///////+9vv/jc37OrP/LXWnN7D/js77///////+/P3+////q6urAAAArKys/////P3+///+////js77N7D/Yrv6+v3/////////8/Pzzs7Od3d3REREeHh4z8/P8/Pz////////+v3/Yrv6xOX8////X2BhMDAwi4uLxsbGn5+fICAgoaGhxcXFi4uLMDAwX2Bh////xOX89/r7/v//lpaWISEhMjIydHR01dXVAAAA1tbWc3NzMzMzISEhl5eX/v//+Pr7////////////nJycWFhYFhYWIyMjX19fIiIiFxcXWFhYnJyc/////////////v///////Pz8tra27u7uo6OjSUlJ////RUVFpaWl7u7ut7e3/f39/////v//////////////nJycWlpaFhYWIiIiYGBgIiIiFhYWWlpanZ2d////////////9/r7/v//lpaWIiIiMzMzc3Nz1dXVAAAA1tbWc3NzMzMzIiIil5eX/v//9/r7w+X8////X2BhLy8vioqKxsbGoKCgICAgoaGhxcXFi4uLLy8vX2Bh////w+X8Yrv6+v3/////////8/Pzzs7Od3d3RUVFeHh4z8/P8/Pz////////+v3/Y7v6N7D/js77///////+/P3+////q6urAAAArKys/////P3+///+////js77N7D/LXWnOrP/js779vv////+////7u7udHNz7+/v///////+9vv/js37OrP/LXWnAQMELnaoN6/+Yrv6wuX++Pz/////////////+Pz/wuX+Yrv6N6/+LnapAQME",
    "剪心辑梦之影": "AAAAV3Kcmsn/fKHcS2GEMT5UKTZLIS9FKTZLMT5US2GFfKHcmsn/V3KcAAAAV3Gbm8r/Z4a1LDlPICw/GCY9MT5So6myMT5SGCY9ISxALDlPZ4a1m8r/V3Gbm8n/ZoW3GyY4LDlNSVVngoqW4ePm5efp293hg4uXSlVoLDhMGyY4ZoW3m8n/c5rWXWh4yMvQ2t3h4+Xo0tXZfIWSW2V1oqixyczS3uDj3N7iyMrPW2V2c5nWSmCEHio+0NTZ293hLzxRJTJIDx42naOt4+XosbW9cnqI293hztLYHik9SmCEMD5UHCpAZ3CA6evsKjdMKDVKKDVLmZ+p////////nKKs3d/jZ3B/HStBMD5TLTlOJDJHS1Zo8/T1SFNlJzRJd4CNlZymtrvC8vP0j5Wh5+nrS1ZoJTJILTlOLTlPJDJIRlJk8fL0XWd3bXaF7O7wjpWgO0dbtLjAg4uX7O3vRVFjJTJILDlPLDlOJjRJPUld9PX2VmFyFSQ6U15ul56o3+Hk////j5ah6uvtPUldJzRKLDlOLjtRKjdMKjhN7O3vd3+MHy1DJzVKl52o////5+nrkJah5efpKjdMKjdMLjtRSWCEKTVHGypBtrvCy87TGSc+IS5FmqCq////kZijxMjNtbnBHCpBKTVHSWCEe6HdLjtQIzBFR1Nm////iZGcCBYvj5ahpKqzh4+b/f39RlFlJDFGLTtQe6Dcmsn/ZYS2JTBBHixBbHWF/v7+u8DGbneGtrrB+vr7anSEHixBJTBBZYS2msn/V3Gbm8r/ZYS0LzxRGic6TFZoyMzR+Pj5yMvRS1ZnGic7LzxRZYS0m8r/V3GbAAAAWHKcmsn/e6HcTGKGJDJIIS5EQU1gIS5EJDJJTGKGe6Dbmsn/WHKdAAAA",
    "羽落空尘之歌": "AAAAnJyc////2trahISEUVFRTU1NTk5OTU1NUVFRhISE3d3d////nJycAAAAnJyc////w8PDXFxcQkJCTU1NTU1NTU1NTU1NTU1NRkZGTk5OsrKy////m5ub////qqqqmJiYeXl5RkZGT09PTU1NTU1NTU1NTU1NSEhIUVFRTk5OuLi4////3t7eR0dH3d3dl5eXQEBAUFBQTU1NTk5OT09PREREsrKy2dnZmpqaSkpK3t7egoKCRkZG5+fnysrKQEBATk5OUFBQTExMOzs7pKSk8vLy6Ojoi4uLOjo6hoaGT09PUlJS2tra8PDwoqKiQkJCRUVFVVVVoqKi////6+vrpaWlTU1NTExMUVFRTU1NSUlJ4ODg29vb/Pz8zc3Nb29vVVVVhYWFjIyMdnZ2RkZGTExMTk5OTU1NUFBQQ0NDsLCw7u7uv7+/////////h4eHZGRkOjo6RkZGTk5OTU1NTU1NTk5OTk5OR0dHZWVl9vb22NjYurq6////3Nzc8PDwnp6eRERET09PTU1NTU1NTU1NUVFRTU1NSkpKz8/P////0NDQtLS06urq////////dnZ2RERET09PTExMUVFRhISERkZGSkpKYGBg8PDw////5+fnsrKywsLC8vLy4eHhTExMUVFRREREhISE3d3dT09PTk5ORkZGbW1t4ODg/v7++fn509PTsbGxv7+/YGBgQkJCUFBQ3Nzc////tra2Pj4+Tk5OSUlJUFBQcXFxtLS07u7u8PDw0dHRoaGhV1dXtLS0////m5ub////tLS0T09PR0dHS0tLSEhITk5OUFBQVVVVVFRUYGBgvb29////m5ubAAAAnJyc////3Nzcg4ODUVFRTk5OTU1NS0tLTk5OgICA19fX////nZ2dAAAA",
    "清邪荡煞之心": "AAAANZxwXP/EStydLYReGU84HE85iKKXK1pGGU43LIReStydXP/ENZxvAAAANJtuXf/FPbSCGk84Gkc0CkApla2j9Pb1HU85FEgyGkc0Gk84PbSCXf/FNJtuXP/FPbaCFT4sG0w3Fkw1OWZT////////ucjCFkozFkw1HE45FT4sPbaBXP/FSt2dGk84GUs2H1I8DUMrLl1JUXhnWX5u7/LxydXPIlM+FEozHE04Gk84SdydLINdF0QxHVE6D0UuNmNQcpKEb4+BNWJPJ1dC8vX00tzYIlM+F0w2GEYyLINdG1A5HE85D0QtWn9v8fTz////////////Zoh6cpGD////r8C5D0UuHE45G1E6G003GEw2IVI95evo////9ff2fpqOpLivzdjTUnlo/f79/P39PmlWEkcwHE44HFA6EEUuSHBf/////v7+k6qgMmBMLl1JL11JjKWb/v7+////UHdnD0QtHVA6G044FEgyNmJP+Pn5/f39WX5uxNHLsMK6f5uP9Pb2////7PDuJVZBGEs1G004G1E6HU45DkMsoLat////fpuOWX5u////////////8fTyXYFyD0UtHE85G1E5LIRdGEUyGE43HE45x9TO+/z8Ml9MLVxIaYp8b4+BNmNPD0QtHVE6F0QxLIReSt2dGk84G003Fks0G044vMvF9vj3ZIZ3VXtrNGFNDEIrH1I8GUs2Gk84SdydXP/FPbaBFT4sHE04GE42EUYvrb+3////////QGpYFUszG003FT4sPbaBXP/ENJtuXf/FPbSBGk84GkYzF0o0Fko07fHvnLKpCkApGkczG084PbSBXf/FNJtvAAAANZxwXP/FStydLIReGU84J1dCg5+THlA6GU43LYReStydXP/FNZ1wAAAA",
    "冥途夜行之灯": "AAAAlEcw/35V0WVEfT4qSCAVOxMIPhYKOxMISCAUfT4q0GVE/35VlEgwAAAAkkcw/39Vq1M4SyYaOhgOVTMqpJKMxbq2pZONVjQqOhgOSyYbq1M4/39Vk0cw/35Vq1M4PB4WRiIYVjIn4tza////////////493cWDQpRiIXPB4Wq1M4/35V0GRDTCYaRyIXMAUAppSP////3NTSdVlR3NXT////qpiTMAQARyIXSyYa0GRDfD4qOhgOVzMooI6ImYV+oY6K0cfEclVN0cjFoY+KmYN+oI6IVzMpOhgOfD4qSCAUVjQq4tza////qZiTIgAAeF1V7erpeF1VIgAAqJaR////4dvZVTQqSCAUOhMHqJaR////29PR0MfEd1xUPRYLZkc+PhYLdltSz8bD29PR////qJaROhMHPRYKx7y5/Pv7dFhQclZN7urqZkg/NQ0CZUY87OjoclVNdlpS+/v7x7y4PRYKOhMHqJaQ////29TS0cjFeF1UPRYKZ0g/PRYKd1xT0sjF3NXT////p5aQOhMHSCAUVTMp4dvZ////qZiTIwAAeF1V7uvqeV1VIwAAqZeR////4dvZVTMpSCAUfT4rOhgOVjMooI2ImoV/o5CM0sjGclZN0cjFo5CMmoV/oI2HVjIoOhkOfT4r0GRDSyYaRyIYMAQAp5aQ////3NXTdVpS29TS////qZiTMAUARyIXSyYa0GRD/35Vq1M4PB4WRiIYVzMo4t3b////////////493cVzQpRiIXPB8Wq1M4/35Vk0cw/39Vq1M4SyYaOhgOVjQqpZOOxbq2pZOOVjQqOhgOSyYbq1M4/39Vk0cwAAAAlEgw/35V0GVEfT4qRyAUOxQIPhYKOxQIRyAUfT4q0GVE/35VlEgwAAAA",
    "衔梦照世之心": "AAAAXT19z5T9pF3jZT2LOSJSMx5JMx5JMx5JOSJSZj2LpF7kz5T9XT19AAAAWDR+xHf/1rzsPCNULhtCNSBMNyBONyBONyBONSBMLhtCPCRU17vsxHf/WDR+xXf/fUKzxsLJiHyUJAs/OyZSNiBNOSNPNiBNOyZSJAs/iHyVxcLJfUKzxXf/qmboLhVHkIWa+/n8RjJbKxRENyFOKRJCNyFOKxRERjJb+/n8kISaLRVHqmboYzqLMR9FzMXT+/v76+jtQy9ZNiBNd2iHNiBNQy9Z6+jt+/v7zMXSMR9FYzqLPSZVIww8tKu9opmtpJuu7Onu1M/Z////1M7Y7OnupJquopqttau9Iww8PSZVNSBKLRZGWUdsnpKpEQAswrvJ////+fb4////wbrIEQAsnpOpWUdsLRZGNSBKNB9JMhtKTTlhhXiTNR5MVEJo8O7xlomh8O7xVEFnNB5MhXiTTTlhMhtKNB9JNCBKMhtKNR9Mh3uUX01xiHuV1M/YOSRQ1M/ZiHuVX0xxh3uUNR9MMhtKNCBKOSJSOyZReGmH7OnuWkdtOCNPsqm6Tjpisqm6OCJPWkht7OnueGmHOyZROSJSYzqKPi1QnpKq/v3+9/X3RzJcNiBMXkxxNh9MRzNc9/b3/v39npKpPi1QYzqLqGXnNB1NLRdETjljp56x7+3xPCZSLBVEPCdS7+3xp52xTjljLRdENB1NqGXnwnP/j1XBLBtALhlFHQM4n5WquK/AEgAtuK+/n5SqHQM4LhlFLBtAj1XBwnP/WDR9xXX/jlS/OyRSMR9GKBFBqJ2yaVh6p52xKBFAMR9FOyRSjlS/xXX/WDR9AAAAVzR9wnP/p2PkZj6NMxpLSjhdvbfESjhdMhpLZj6Np2TlwnP/VzR9AAAA",
    "镜影流电之瞬": "AAAAWzh/tGT8unj938H/+vT///7///7///7/+vT/38H/uXf9tGT8Wzh/AAAAWzh/tmX/ypf++PH+/////////v7+/v7+/v7+///+///+9u/9yZX8tWX/Wzh/tmb/zZn//v/+/////fz+/fz9////////////////////////////zpr/tGT/s3H38O3z////+Pf5////////+vr6+/v78vLy4uLi09PTysrLycnJ5ODnvHn95Mj6ur+28vHz29vbp6eny8vLGBgYKCgoSUlJbW1toKCgwcHB2djZ9vf14sX///3/7OzrkI+Q8fHxHBwcBgYGUFBQampqYWFhZmZmfX19zs7O////////+/f//Pz9////xMTEe3t7gYGBQ0ND5eXlenp6g4ODISEhKCgov7+/8/Pz/v7+////////+/v7////gICAXl5eW1tbb29v////w8PDSEhIXl5e/////f39//////7//////////Pz8/v7+KysrU1NTwsLCkJCQUVFRMDAwV1dX/f39/Pz8////////+/j///7//Pv8////v7+/AAAAQUFBTU1NcnJyLy8v7u7u/v///f3+//7/+/j/4cT//////v3//////f393d3dLy8vHh4eiYmJhoaG/////Pz8/v3/////4cT/uXf++vb//////v3//Pz8////i4uL0NDQg4OD5eXl/v7+/fz+////+vb/uXf+tWX/ypf+/////////v3/9PT08/Pz6OjonJyc/////Pv9////////ypf+tWX/Wzh/tmX/ypf++PL////////+////vLy839/f///+///++PH/y5f+tmX/Wzh/AAAAWzh/tGT8unj938H/+fT+/fz939/f////+vX/38H/uXf9tGT8Wzh/AAAA",
    "茜染怀想之花": "AAAAN00QoOItnNwtb5YlSFwfO0gcOUYaO0gbSl4fcJklnd4tnt8tMkcPAAAAOVERpOkvjcUrRlkeND4bOUUcNkMWrrSiSVUtND8WNT4cSFwej8krouUuNEkPoeMujMQrO0YeOkQfQ1EjMT8QdX5f////m6KMLjwNRFIkOUMePEgfj8krnuAtmtktRVceKTUMLz4MLDoLKTcHz9LI8fLv6ermO0gcKDcGMUAOKTQMRlkcnd0uZ40gQEkptLqmtLiopqyYbHZV8PHt3N/X////f4huqK6bvsO0xcq7XmVMZY4aRlcgLDkMs7in////4ePc+vr5zdDG3+LazNDG+vr55+nk/Pz74uTdNUEYRloeOkcdOUYZOEUa2dzT3uDZy87Cub6vx8u+uL6vztHG0tXL7/DsVWA7MkASPUkfOUUcPUoeNkMWPUkf3+Haxcm8ub2uOUYar7Siu7+x8/PxXWdELTsMP0whOkYbOUYcPkseLz0PnaOO8PHtztHGvsK0jpZ9vsK0y8/D6uvnwcW3O0ccOkcaO0gdRFQhLDkLe4Rm////2t3U8vPvt7yu4uTetbqs9/f12NvS////q7KeKTYJSFkiYoYhOkQi3eDV7u/s5ObftLmp7e7q3N7W9/j1tbqr4ePd7O3p8/XwVVxBYocbk9AqR1cmSVMuSFUqP0wiKTcH2tzU6Orl8vPwPksgNkQXS1gtR1EtT18rltQqpuswgrUnLzgVNUEXPkweMD0OkpmB////tLmpMT8QP00fNEAXMDoVhLgmpOgvRmMUqO4whLcqQE8eNj8cOEQZP0wg1djOWGM9Mj8SN0AdQVEeh7sqp+0wQVsTAAAARmMVpuovldEsY4QjQE8eNkIYSVQuOEQbQVAdZIYjltMspekvQl0TAAAA",
}
ECHO_SET_AT, ECHO_SET_SIZE = (125, 589), 15
ECHO_SET_MIN, ECHO_SET_GAP = 0.65, 0.12
_ECHO_SET_T = {}


def echo_set(frame):
    """识别拾取弹窗上的声骸套装徽章，返回 (套装名或None, 最高分, 领先次高分差值)。"""
    import numpy as np  # noqa: PLC0415 - 仅 OK-WW 运行时可用，避免测试脱离 numpy 报错
    if not _ECHO_SET_T:
        import base64  # noqa: PLC0415
        for name, b64 in ECHO_SET_BADGES.items():
            _ECHO_SET_T[name] = np.frombuffer(base64.b64decode(b64), dtype=np.uint8).reshape(
                ECHO_SET_SIZE, ECHO_SET_SIZE, 3).astype(np.float64)

    def ncc(a, b):
        a = a - a.mean()
        b = b - b.mean()
        d = float(np.sqrt((a * a).sum() * (b * b).sum()))
        return float((a * b).sum()) / d if d else 0.0

    h, w = frame.shape[:2]
    sx, sy = w / 1920.0, h / 1080.0
    crops = []
    for dy in range(-3, 4):
        for dx in range(-3, 4):
            rows = ((ECHO_SET_AT[1] + dy + np.arange(ECHO_SET_SIZE)) * sy).astype(int)
            cols = ((ECHO_SET_AT[0] + dx + np.arange(ECHO_SET_SIZE)) * sx).astype(int)
            if rows.min() < 0 or cols.min() < 0 or rows.max() >= h or cols.max() >= w:
                continue
            crops.append(frame[np.ix_(rows, cols)][..., 2::-1].astype(np.float64))   # BGR -> RGB
    scores = {}
    for name, t in _ECHO_SET_T.items():
        scores[name] = max((0.5 * ncc(c.mean(axis=2), t.mean(axis=2)) + 0.5 * ncc(c, t) for c in crops),
                           default=-1.0)
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    best, lead = ranked[0][1], ranked[0][1] - ranked[1][1]
    name = ranked[0][0] if best >= ECHO_SET_MIN and lead >= ECHO_SET_GAP else None
    return name, best, lead


def echo_stat(text):
    """提取声骸拾取弹窗第二行主词条，必须全串命中 ECHO_STATS，绝不模糊猜测。"""
    left = re.sub(r"[^\u4e00-\u9fff]", "", text or "")
    return left if left in ECHO_STATS else None


def _echo_drop_stat(task):
    """纯刷 4C 声骸拾取时轮询识别主词条与套装并写一行统计日志，绝不拖垮刷本循环。"""
    def stop(exc):
        return TaskDisabledException is not Exception and isinstance(exc, TaskDisabledException)

    raw, stat, looks, frame = "", None, 0, None
    try:
        while looks < _TOAST_LOOKS:
            looks += 1
            try:
                task.next_frame()
            except Exception as exc:  # noqa: BLE001
                if stop(exc):
                    raise
            frame = getattr(task, "frame", None)
            found = task.ocr(box=task.box_of_screen(*ECHO_CARD_BOX)) or []
            top, bottom = task.height_of_screen(ECHO_STAT_ROW[0]), task.height_of_screen(ECHO_STAT_ROW[1])
            row = [b for b in found if getattr(b, "y", None) is not None and getattr(b, "height", None) is not None
                   and top <= b.y + b.height / 2 <= bottom]
            names = [str(getattr(b, "name", b)).strip() for b in row]
            read = " ".join(names).strip()
            raw = read or raw
            got = {st for st in (echo_stat(n) for n in names) if st}
            stat = got.pop() if len(got) == 1 else None
            if stat or looks >= _TOAST_LOOKS:
                break
            task.sleep(_TOAST_STEP)
    except Exception as exc:  # noqa: BLE001
        if stop(exc):
            raise
        raw = f"读不出（{exc!r}）"
    sonata, score, lead = None, 0.0, 0.0
    if stat and frame is not None:
        try:
            sonata, score, lead = echo_set(frame)
        except Exception as exc:  # noqa: BLE001
            if stop(exc):
                raise
    try:
        task.log_info(f"{ECHO_DROP_LINE}stat={stat or 'unknown'} set={sonata or 'unknown'} "
                      f"setscore={score:.2f}/{lead:.2f} looks={looks} raw={raw[:60]!r}")
    except Exception:  # noqa: BLE001
        pass
    return stat


# -- 周本（战歌重奏）：领奖、动用备用体力、退本重进与次数回读 -------------------------
_WEEKLY_LEFT = re.compile(r"次数[^0-9]{0,6}(\d)\s*[/／]\s*3")


def _weekly_left(text):
    """从进本前选等级页 OCR 文本里提取本周剩余领奖次数（0~3），读不到返回 None。"""
    m = _WEEKLY_LEFT.search(text or "")
    return int(m.group(1)) if m else None


def _after_claim(task):
    """周本领奖并点「退出副本」后走上游原路重进，顺带在选等级页回读剩余次数核对是否真领到。
    读不到、对不上都只截图写警告，照常接着打（用户 11-30 08:27：第一优先是正常运行）；
    一次任务最多打 _WEEKLY_MAX_LAPS 趟，防止领奖真坏了时死循环白打。重进没做成先重试 1 次，还不行就回主界面、跳过周本。"""
    before = getattr(task, "_ark_weekly_left", None)
    task._ark_weekly_left = None      # 消费本次读数，下一趟进本前重新读
    laps = getattr(task, "_ark_weekly_laps", 0) + 1
    task._ark_weekly_laps = laps
    if laps >= _WEEKLY_MAX_LAPS:
        _skip_round(task, "weekly_max_laps",
                    f"周本领奖：这次任务已经打了 {laps} 趟周本，到上限了，不再进本")
    if before is None:
        task.log_info("周本领奖：进本前没读到本周剩余次数，这次领没领到核对不了，照常重新进本接着打")
    elif before <= 1:
        task.log_info("周本领奖：本周三次已领满，回选等级页读一眼次数核对（读到 0/3 就不进本）")
    else:
        task.log_info(f"周本领奖：本周还剩 {before - 1} 次，重新进本接着打（选等级页上回读次数）")
    failed = None
    for attempt in range(2):
        task._ark_claim_before = before
        failed = None
        try:
            task.teleport_to_configured_boss_and_prepare()
        except TaskDisabledException:
            raise
        except Exception as exc:  # noqa: BLE001 - 重进没做成：重试 1 次
            failed = exc
        finally:
            pending, task._ark_claim_before = getattr(task, "_ark_claim_before", None), None
        if failed is None:
            break
        task.log_info(f"周本领奖：重新进本没做成（第 {attempt + 1} 次）：{failed!r}")
    if pending is not None and before is not None and failed is None:
        _shot(task, "weekly_readback_unread")
        task.log_info("周本领奖：重新进本没经过选等级页，次数没回读，照常接着打")
    if failed is not None:
        try:
            task.ensure_main(time_out=60)
        except TaskDisabledException:
            raise
        except Exception:  # noqa: BLE001
            pass
        _skip_round(task, "weekly_reenter_failed", f"周本领奖：重新进本试了 2 次都没做成（{failed!r}），回主界面、跳过周本")
    return True


def _readback(task, before, after, raw):
    """领奖后在选等级页回读剩余次数：减了 1 就记确认领到；读不到、没变、对不上都截图写警告，照常接着打。"""
    if after is None:
        _shot(task, "weekly_readback_unread")
        task.log_info(f"周本领奖：回读没读到本周剩余次数（选等级页读到 {raw}），照常接着打")
        return
    if after == before - 1:
        task.log_info(f"周本领奖：回读确认领到，本周剩余 {before}/3→{after}/3")
        return
    if after == before:
        _shot(task, "weekly_claim_unchanged")
        task.log_info(f"周本领奖：回读次数没变（{after}/3），这次多半没领到，照常接着打")
        return
    _shot(task, "weekly_readback_mismatch")
    task.log_info(f"周本领奖：回读对不上，本周剩余 {before}/3→{after}/3，照常接着打")


def _weekly(task) -> bool:
    return str(task.config.get("Teleport to Boss") or "") == "Weekly Challenge"


_WEEKLY_COMBAT_RESUME_MAX = 5


def _install_claim():
    """挂载周本领奖与走去结晶钩子（不改上游源码）。

    上游在周本副本内打完后下一圈会按 ESC 退本（FarmEchoTask.py:147-152），开启传送时后续走
    enter_configured_boss_realm_from_f，不会主动去结晶领奖；因此我们在 FarmEchoTask 的
    handle_claim_button 与 incr_drop 上包一层：周本打完去结晶按 F、读顶栏波片与备用体力、
    确认领奖并点退出副本，再重进回读次数；纯刷 4C 声骸模式（NO_CLAIM 存在）下完全放手给上游。
    """
    from src.task.FarmEchoTask import FarmEchoTask

    upstream_incr = FarmEchoTask.incr_drop
    upstream_claim = getattr(FarmEchoTask, "handle_claim_button", None)

    @override(FarmEchoTask, "handle_claim_button")
    def handle_claim_button(self):
        if not _weekly(self) or farming_echoes():
            return upstream_claim(self)
        if not self.wait_until(self.has_claim, raise_if_not_found=False, time_out=1.5):
            return None
        self.sleep(0.5)
        found, text = _screen_read(self)
        if "领取奖励" not in text:
            return upstream_claim(self)
        # 备用体力和正常波片完全等价（用户 11-30 16:22：「这两个本来就是一回事」），不存在「白耗备用体力」。
        # 顶栏读数只用来提早省一次点击：明确读到波片 + 备用 < 60 才取消跳过；读不全就照常点确认，由游戏决定——
        # 弹出「要不要用备用体力」的框（gem_add_stamina，上游 use_stamina 同一段写法）就用备用体力补，补完还不够再取消跳过。
        # 唯一的红线：绝不点结晶溶剂、星声。备用体力为 0 时游戏弹的是同一个框（换成结晶溶剂、星声），
        # 所以点之前先在框上重读备用体力，明确 > 0 才点（_topup_takes_backup）。
        wave, spare = _waveplates(self, found)
        for _ in range(_BAR_REREADS):
            if wave is not None and spare is not None:
                break
            self.sleep(0.5)
            found, text = _screen_read(self)
            wave, spare = _waveplates(self, found)
        self.log_info(f"周本领奖：顶栏读到波片 {wave}/240，备用 {spare}")
        if wave is not None and spare is not None and wave + spare < _CLAIM_COST:
            self.log_info(f"结晶波片不足，取消并跳过本次周本（波片 {wave} + 备用 {spare}，"
                          f"不够领一次的 {_CLAIM_COST}）")
            _shot(self, "weekly_short_claim")
            self.click_dialog_left_button()
            self.sleep(1)
            _skip_short(self)
        self.log_info(f"周本领奖：认出弹窗，点确认。读到 {text[:400]}")
        btn = self.click_dialog_right_button()
        if self.wait_feature("gem_add_stamina", horizontal_variance=0.4, vertical_variance=0.05,
                             time_out=3, settle_time=0.5):
            if not _topup_takes_backup(self, "周本领奖："):
                # 备用体力为 0 或读不出：这个框点下去花的是结晶溶剂、星声（10-12 15:29、15:31），不点。
                _shot(self, "weekly_topup_no_backup")
                self.log_info("结晶波片不足，取消并跳过本次周本（补充框上备用体力是 0 或读不出，"
                              "点下去会花结晶溶剂、星声，不点补充）")
                self.back(after_sleep=1)
                self.click_dialog_left_button()
                _skip_short(self)
            self.log_info("周本领奖：波片不够，动用备用体力")
            self.click_relative(0.70, 0.71, hcenter=True, after_sleep=1)
            self.click_relative(0.70, 0.71, hcenter=True, after_sleep=1)
            self.back(after_sleep=1)
            self.click(btn, after_sleep=1)
            if self.wait_feature("gem_add_stamina", horizontal_variance=0.4, vertical_variance=0.05,
                                 time_out=3, settle_time=0.5):
                _shot(self, "weekly_short_claim")
                self.log_info("结晶波片不足，取消并跳过本次周本（备用体力用上了仍不够 60，不点补充）")
                self.back(after_sleep=1)
                self.click_dialog_left_button()
                _skip_short(self)
        _shot(self, "weekly_claimed")
        self.log_info("周本领奖：已点确认")
        if self.wait_click_ocr(match=re.compile("退出副本"), time_out=15, raise_if_not_found=False,
                               after_sleep=2):
            self.log_info("周本领奖：结算页点了「退出副本」")
            self.wait_in_team_and_world(time_out=120)
            self._ark_claimed = True
        else:
            _stop(self, "weekly_no_settlement",
                  f"周本领奖：点了确认后没等到结算页（没有「退出副本」），停下不按 ESC。"
                  f"整屏读到 {_screen_text(self)[:400]}")
        return True

    @override(FarmEchoTask, "incr_drop")
    def incr_drop(self, dropped):
        if dropped and farming_echoes():
            _echo_drop_stat(self)
        upstream_incr(self, dropped)
        if not _weekly(self) or farming_echoes():
            return
        if getattr(self, "_ark_claimed", False):
            self._ark_claimed = False
            _after_claim(self)
            return
        if not getattr(self, "_in_realm", False) or self.in_world():
            return
        # 拾取中途若 Boss 切阶段重新进战，先打完再找结晶领奖，并限制补打次数防死循环。
        for _ in range(_WEEKLY_COMBAT_RESUME_MAX):
            if not getattr(self, "_in_combat", False):
                break
            self.log_info("周本领奖：拾取阶段已重新进入战斗（Boss 未打完），继续打完再领奖")
            self._in_combat = False
            self.combat_once(wait_combat_time=5, raise_if_not_found=False)
            if getattr(self, "is_revived", False):
                return
            if self.pick_echo() or self.walk_find_echo():
                upstream_incr(self, True)
            if getattr(self, "_ark_claimed", False):
                self._ark_claimed = False
                _after_claim(self)
                return
        if getattr(self, "_in_combat", False):
            self.log_info(f"周本领奖：连续补打 {_WEEKLY_COMBAT_RESUME_MAX} 次后仍标记在战斗中，不再循环补打")
            self._in_combat = False
        if not _find_weekly_crystal(self):
            _stop(self, "weekly_no_crystal",
                  f"周本领奖：这一圈打完没看到结晶，不领就会被上游按 ESC 退本，停下。整屏读到 {_screen_text(self)[:400]}")
        self.log_info("周本领奖：打完了，去结晶按 F")
        self._ark_claimed = False
        for attempt in range(2):
            if attempt > 0:
                self.log_info("周本领奖：交互后没弹出领奖框，重新找结晶再试一次")
                if not _find_weekly_crystal(self):
                    _stop(self, "weekly_no_crystal",
                          f"周本领奖：交互后没弹出领奖框，再次环顾也没看到结晶，停下。整屏读到 {_screen_text(self)[:400]}")
            try:
                self.walk_to_treasure()
            except TaskDisabledException:
                raise
            except Exception as exc:  # noqa: BLE001 - 没走到结晶直接报错停机
                _stop(self, "weekly_walk_failed",
                      f"周本领奖：没走到结晶 {exc!r}，不领就会被上游按 ESC 退本，停下。整屏读到 {_screen_text(self)[:400]}")
            self.pick_f()
            if getattr(self, "_ark_claimed", False):
                break
        if not getattr(self, "_ark_claimed", False):
            _stop(self, "weekly_claim_not_opened",
                  f"周本领奖：走到结晶交互两次都没弹出领奖框，不让它静默退本漏领，停下。整屏读到 {_screen_text(self)[:400]}")
        self._ark_claimed = False
        _after_claim(self)


class _EarlyOpen(Exception):
    """点完「限时提前开放」确认前往后直接落入副本战斗场地。"""


def _crystal_in_view(task) -> bool:
    if task.find_treasure_icon():
        return True
    find_claim = getattr(task, "find_f_with_claim_text", None)
    return bool(find_claim and find_claim())


def _find_weekly_crystal(task) -> bool:
    """找周本领奖结晶：先正前方等 5 秒，没看到就原地转视角环顾 4 次。"""
    if task.wait_until(lambda: _crystal_in_view(task), time_out=5, raise_if_not_found=False):
        return True
    center = getattr(task, "center_camera", None)
    if not center:
        return False
    task.log_info("周本领奖：当前视角没看到结晶，转视角环顾场地")
    for _ in range(4):
        task.send_key("a", down_time=0.05)
        task.sleep(0.5)
        center()
        if task.wait_until(lambda: _crystal_in_view(task), time_out=1.5, raise_if_not_found=False):
            return True
    return False


_BOOK_SCREENS = ['fast_travel_custom', 'gray_teleport', 'remove_custom', 'team_close']
_ENTRY_LOOKS = 60       # 确认前往后每 2 秒看一次，共 120 秒，与上游进本上限一致
_WORLD_LOOKS = 3        # 连续 3 次都在大世界才判定落回大世界


def _entry_unknown(task, seen, why):
    """进本画面认不出：截图、记录整屏文本、停机不瞎走。"""
    _shot(task, "weekly_entry_unknown")
    task.log_info(f"进本：{why}这一屏认不出，停下不走（不去大世界走路）。整屏读到 {seen[:600]}")


def _after_confirm(task):
    """点完「确认前往」后持续识别落点：队伍页/选等级页返回 True，直接入场抛 _EarlyOpen，未知停机。"""
    seen, world = "", 0
    weekly = str(task.config.get("Teleport to Boss") or "") == "Weekly Challenge"
    for _ in range(_ENTRY_LOOKS):
        task.sleep(2)
        feature = task.wait_feature(_BOOK_SCREENS, time_out=0.5, settle_time=0, raise_if_not_found=False)
        if feature is not None and getattr(feature, "name", "") == "team_close":
            _shot(task, "early_open_team")
            task.log_info("限时提前开放：确认后是队伍界面，按上游原路进本")
            return True
        if feature is not None:
            if weekly:
                _entry_unknown(task, _screen_text(task), "限时提前开放确认后出了传送地图（周本不该有），")
                raise RuntimeError("限时提前开放确认后是传送地图，周本不走")
            _shot(task, "early_open_map")
            task.log_info(f"限时提前开放：确认后是传送地图（{feature.name}），按上游传送原路走")
            return False
        seen = _screen_text(task)
        if "单人挑战" in seen or "推荐等级" in seen:
            _shot(task, "early_open_team")
            task.log_info(f"限时提前开放：确认后是这个 Boss 的选等级页，按正常进本走（选等级→单人挑战→开启挑战）。"
                          f"整屏读到 {seen[:600]}")
            return True
        if task.in_team_and_world():
            if task.in_realm():
                _shot(task, "early_open_landed")
                task.log_info(f"限时提前开放：确认后直接进场，in_realm=True，整屏读到 {seen[:600]}")
                raise _EarlyOpen
            world += 1
            if world >= _WORLD_LOOKS:
                break
        else:
            world = 0
    _entry_unknown(task, seen, f"限时提前开放确认后（in_world={bool(task.in_world())}）")
    raise RuntimeError("限时提前开放确认后画面认不出，停下")


def _install_teleport():
    """挂载图鉴传送钩子：识别限时提前开放剧情提示框、多等 15 秒传送界面、透传主动跳过信号。"""
    from ok import TaskDisabledException
    from src.task.BaseWWTask import BaseWWTask
    from src.task.FarmEchoTask import FarmEchoTask

    inner = BaseWWTask.click_on_book_target

    @override(BaseWWTask, "click_on_book_target")
    def click_on_book_target(self, serial_number, total_number, structure=None):
        try:
            return inner(self, serial_number, total_number, structure)
        except Exception:
            try:
                found = self.ocr(box=self.box_of_screen(0.25, 0.40, 0.78, 0.56)) or []
            except Exception:
                raise
            text = ' '.join(str(b) for b in found)
            if '确认前往' not in text and '剧情体验' not in text:
                self.log_info(f'传送前没认出提示框，这块屏幕读到：{text[:120]!r}')
                again = self.wait_feature(
                    _BOOK_SCREENS,
                    time_out=15, settle_time=0.5, raise_if_not_found=False)
                if not again:
                    _entry_unknown(self, _screen_text(self), "点了前往，传送界面多等 15 秒也没来，")
                    raise
                self.log_info('传送界面来晚了，多等 15 秒等到了，接着走')
                return again.name == 'team_close'
            self.log_info(f'限时提前开放的剧情提示框，点确认前往。框里读到：{text[:160]}')
            self.click_dialog_right_button()
            try:
                return _after_confirm(self)
            except _EarlyOpen:
                if getattr(self, "_ark_boss_teleport", False):
                    raise _EarlyOpen from None
                return True

    outer = FarmEchoTask.teleport_to_configured_boss

    @override(FarmEchoTask, "teleport_to_configured_boss")
    def teleport_to_configured_boss(self):
        self._ark_boss_teleport = True
        try:
            return outer(self)
        except _EarlyOpen:
            return True
        finally:
            self._ark_boss_teleport = False

    prepare = FarmEchoTask.teleport_to_configured_boss_and_prepare

    @override(FarmEchoTask, "teleport_to_configured_boss_and_prepare")
    def teleport_to_configured_boss_and_prepare(self):
        # 上游把内部异常全包进 RuntimeError，导致主动跳过信号 TaskDisabledException 被当失败重试；这里拆包还原。
        try:
            return prepare(self)
        except RuntimeError as exc:
            if isinstance(exc.__cause__, TaskDisabledException):
                raise exc.__cause__ from None
            raise


# -- 周本/强敌进本：「单人挑战」补点与弹窗护栏常数 -----------------------------------
SOLO_BOX = (0.60, 0.84, 0.98, 0.96)
_SOLO_WAIT = 5          # 每次点完单人挑战后等待开启挑战的秒数
_SOLO_RETRIES = 3       # 最多补点单人挑战次数
_CHALLENGE_LOOKS = 6    # 点完开启挑战后轮询是否弹出未知对话框的次数
_CHALLENGE_TRIES = 3    # 开启挑战后弹出认不出的框：点取消再开，同一次最多试几回才停
_BAR_REREADS = 3        # 领奖框、提醒框上顶栏波片没读全时重读几次
_LEFT_REREADS = 3       # 选等级页上「次数 x/3」没读到时重读几次
_WEEKLY_MAX_LAPS = 4    # 一次任务里最多打几趟周本（回读对不上时照常接着打，靠这个上限防死循环）
_LEVEL_PAGE_LOOKS = 6   # 强敌传送后等待选等级页的轮询次数
BOSS_LEVEL_LINE = "刷声骸选等级："
_SOLO_DIALOG_WAIT = 2
_CONFIRM_BTNS = ['confirm_btn_hcenter_vcenter', 'confirm_btn_highlight_hcenter_vcenter']


def _confirm_solo(task):
    """确认「单人挑战」已被游戏接住；若仍停在单人挑战页则按 OCR 坐标补点，返回补点次数。"""
    for n in range(_SOLO_RETRIES + 1):
        if task.wait_feature("team_start_challenge", time_out=_SOLO_WAIT, raise_if_not_found=False):
            if n:
                task.log_info(f"周本：补点单人挑战 {n} 次后等到了开启挑战")
            return n
        if n == _SOLO_RETRIES:
            break
        seen = task.ocr(box=task.box_of_screen(0.0, 0.0, 1.0, 1.0)) or []
        text = " ".join(str(getattr(b, "name", b)) for b in seen)
        solo = [b for b in (task.ocr(box=task.box_of_screen(*SOLO_BOX)) or [])
                if "单人挑战" in str(getattr(b, "name", ""))]
        if not solo:
            task.log_info(f"周本：{_SOLO_WAIT} 秒没等到开启挑战，屏上也没有单人挑战，整屏读到: {text[:160]}")
            return n
        b = solo[0]
        try:
            task.screenshot(f"solo_retry_{n + 1}")
        except Exception:
            pass
        task.log_info(f"周本：点单人挑战后 {_SOLO_WAIT} 秒没等到开启挑战，屏上仍是单人挑战，"
                      f"补点第 {n + 1} 次 ({b.x + b.width // 2},{b.y + b.height // 2})")
        task.click_box(b, after_sleep=0)
    task.log_info(f"周本：补点单人挑战 {_SOLO_RETRIES} 次都没进开启挑战")
    return _SOLO_RETRIES


# === [okww_files/parts/boss_material.py.txt] ===
# -- 培养目标强敌突破材料专刷（仅当标记文件存在时接管日常体力） ---------------------
# 每圈回到 F2「素材获取 → 培养目标」读取已有/需求数量，刷满即自动停手且不误刷无音区。
BOSS_MATERIAL_FILE = r"C:\ProgramData\ark-okww-boss-material.json"
BOSS_LINE = "强敌领奖："
_BOSS_ROW_DEFAULT = "共鸣者突破材料"
_COUNT_RE = re.compile(r"(\d{1,3})\s*[/／]\s*(\d{1,3})")
_BOSS_MAX_LAPS = 12         # 单趟最大圈数上限，防死循环
_BOSS_MAX_REVIVES = 3       # 倒地复活上限，与 TacetTask 保持一致
_BOOK_MENU = ("讨伐强敌", "无音清剿", "凝素领域", "模拟领域")
_BOSS_MAX_RETRIES = 2       # 进页或未到宝箱前的最大重进次数


def _boss_material_want():
    """读取培养目标强敌配置；无文件返回 None，损坏返回 {'error': ...}。"""
    try:
        with open(BOSS_MATERIAL_FILE, encoding="utf-8") as fh:
            got = json.load(fh)
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        return {"error": repr(exc)}
    if not isinstance(got, dict) or not str(got.get("target") or "").strip():
        return {"error": f"认不出的内容 {str(got)[:120]}"}
    return {"target": str(got["target"]).strip(), "row": str(got.get("row") or _BOSS_ROW_DEFAULT).strip()}


def _row_listed(found, row_name):
    """培养目标右侧列表是否仍显示精确名称 `row_name`（避免左侧菜单「产出共鸣者突破材料」误匹配）。"""
    return any(str(getattr(b, "name", b)).strip() == row_name for b in found)


def _boss_row(found, row_name):
    """解析培养目标页上 `row_name` 对应行的 (已有数量, 需求数量, 直接挑战按钮框)。"""
    def name(b):
        return str(getattr(b, "name", b)).strip()
    label = next((b for b in found if name(b) == row_name), None)
    if label is None:
        return None, None, None
    h = max(getattr(label, "height", 0) or 0, 1)

    def on_line(b, below):
        return b.x > label.x and label.y - h * 1.5 <= b.y <= label.y + h * below

    counts = [(b, m) for b in found if (m := _COUNT_RE.fullmatch(name(b))) and on_line(b, 3.0)]
    btns = [b for b in found if "直接挑战" in name(b) and on_line(b, 1.5)]
    owned = need = btn = None
    if counts:
        _, m = min(counts, key=lambda c: abs(c[0].y - label.y))
        owned, need = int(m.group(1)), int(m.group(2))
    if btns:
        btn = min(btns, key=lambda b: abs(b.y - label.y))
    return owned, need, btn


def _boss_material(task):
    """把日常体力专刷给培养目标的强敌突破材料，返回 'off' / 'complete' / 'short' / 'laps'。"""
    want = _boss_material_want()
    if want is None:
        return "off"
    if "error" in want:
        task.log_error(f"{BOSS_LINE}设置读不出（{BOSS_MATERIAL_FILE}：{want['error']}），体力这趟不刷")
        return "off"
    revives = retries = 0
    for lap in range(_BOSS_MAX_LAPS + 1):
        try:
            task.openF2Book("gray_book_boss")
        except TaskDisabledException:
            raise
        except Exception as exc:  # noqa: BLE001
            retries += 1
            _shot(task, "boss_material_book")
            if retries > _BOSS_MAX_RETRIES:
                raise RuntimeError(f"{BOSS_LINE}连着 {retries} 次没打开 F2 指南，停下：{exc!r}") from exc
            task.log_info(f"{BOSS_LINE}F2 指南没打开（{exc!r}），回主界面再试（第 {retries} 次）")
            try:
                task.ensure_main(time_out=180)
            except Exception:  # noqa: BLE001
                pass
            continue
        # 在左侧栏定位「培养目标」真实文字框点击，避免目标练满消失后盲点固定坐标点进模拟领域。
        entry, menu_seen = None, 0
        for look0 in range(3):
            if look0:
                task.sleep(1)
            found0, text0 = _screen_read(task)
            entry = next((b for b in found0 if "培养目标" in str(getattr(b, "name", b))), None)
            if entry is not None:
                break
            if any(k in text0 for k in _BOOK_MENU):
                menu_seen += 1
        if entry is None and menu_seen >= 3:
            task.log_info(f"{BOSS_LINE}{want['target']}的{want['row']}已经够了（素材获取左栏没有「培养目标」这一格，"
                          f"{want['target']}练满了或培养目标已取消），体力先留着不刷（无音区关着，等定下一个刷什么）")
            task.back(after_sleep=1)
            return "complete"
        if entry is not None:
            task.click_box(entry, after_sleep=2)
        else:
            task.click_relative(0.22, 0.17, after_sleep=2)
        found, text = [], ""
        panel = 0
        for look in range(12):
            if look:
                task.sleep(1)
            found, text = _screen_read(task)
            if want["target"] in text and _row_listed(found, want["row"]):
                break
            if "所需材料" in text:
                panel += 1
                if panel >= 3:
                    break
        if want["target"] not in text and not _row_listed(found, want["row"]) and "所需材料" not in text:
            retries += 1
            _shot(task, "boss_material_page")
            if retries > _BOSS_MAX_RETRIES:
                raise RuntimeError(f"{BOSS_LINE}连着 {retries} 次没等到培养目标页，停下。整屏读到 {_names(found) or text[:300]}")
            task.log_info(f"{BOSS_LINE}培养目标页没出来，回主界面再试（第 {retries} 次）")
            try:
                task.ensure_main(time_out=180)
            except Exception:  # noqa: BLE001
                pass
            continue
        if want["target"] not in text:
            _shot(task, "boss_material_target")
            task.log_error(f"{BOSS_LINE}培养目标不是{want['target']}，不刷强敌，体力这趟不刷。整屏读到 {_names(found) or text[:300]}")
            task.back(after_sleep=1)
            return "off"
        owned, need, btn = _boss_row(found, want["row"])
        if not _row_listed(found, want["row"]) and "所需材料" in text:
            task.log_info(f"{BOSS_LINE}{want['target']}的{want['row']}已经够了（培养目标页上不再列这一行），"
                          f"体力先留着不刷（无音区关着，等定下一个刷什么）")
            task.back(after_sleep=1)
            return "complete"
        if owned is None or btn is None:
            _shot(task, "boss_material_row")
            raise RuntimeError(f"{BOSS_LINE}培养目标页上没认出「{want['row']}」那一行"
                               f"（数量 {owned}/{need}，直接挑战 {'有' if btn else '没有'}）。整屏读到 {_names(found) or text[:400]}")
        task.info_set("boss material", f"{owned}/{need}")
        task.log_info(f"{BOSS_LINE}{want['target']}的{want['row']} {owned}/{need}")
        if owned >= need:
            task.log_info(f"{BOSS_LINE}{want['target']}的{want['row']}已经够了（{owned}/{need}），体力先留着不刷（无音区关着，等定下一个刷什么）")
            task.back(after_sleep=1)
            return "complete"
        current, back_up, total = task.get_stamina()
        if total < 0:
            _shot(task, "boss_material_stamina")
            raise RuntimeError(f"{BOSS_LINE}培养目标页上没读到体力。整屏读到 {text[:300]}")
        if total < _CLAIM_COST:
            task.log_info(f"{BOSS_LINE}体力 {current} + 备用 {back_up} 不够领一次的 {_CLAIM_COST}，这趟刷完")
            task.back(after_sleep=1)
            return "short"
        if lap >= _BOSS_MAX_LAPS:
            task.log_error(f"{BOSS_LINE}已经打了 {lap} 圈还没停，停下，剩下的体力不刷")
            task.back(after_sleep=1)
            return "laps"
        task.click_box(btn, after_sleep=3)
        task.click_team_challenge()
        try:
            task.wait_in_team_and_world(time_out=120)
            task.combat_once(target=True)
            task.walk_to_treasure()
            task.pick_f(handle_claim=False)
        except TaskDisabledException:
            raise
        except CharRevivedException as revived:
            revives += 1
            if revives >= _BOSS_MAX_REVIVES:
                raise RuntimeError(f"{BOSS_LINE}倒下复活了 {revives} 次，不再打") from revived
            task.log_info(f"{BOSS_LINE}倒下复活了，从培养目标页重新进")
            continue
        except Exception as exc:  # noqa: BLE001
            retries += 1
            _shot(task, "boss_material_lap_failed")
            if retries > _BOSS_MAX_RETRIES:
                raise RuntimeError(f"{BOSS_LINE}连着 {retries} 圈没打成，停下：{exc!r}") from exc
            task.log_info(f"{BOSS_LINE}这一圈没打成（{exc!r}），回塔回血后从培养目标页重进（第 {retries} 次）")
            try:
                task.ensure_main(time_out=180)
            except Exception:  # noqa: BLE001
                pass
            try:
                task.teleport_to_heal()
            except Exception as heal:  # noqa: BLE001
                task.log_info(f"{BOSS_LINE}回塔回血没成（{heal!r}），照样重进")
            continue
        used = _boss_claim(task, owned, need)
        if not used:
            return "short"
    return "laps"


def _boss_claim(task, owned, need):
    """强敌打完按 F 后的领奖与退出副本，返回消耗波片数（不够领返回 0）。"""
    if not task.wait_until(lambda: "领取奖励" in _screen_text(task), time_out=6, raise_if_not_found=False):
        _shot(task, "boss_material_no_claim")
        raise RuntimeError(f"{BOSS_LINE}打完走到宝箱按 F，没出「领取奖励」框。整屏读到 {_screen_text(task)[:400]}")
    for look in range(5):
        if look:
            task.sleep(1)
        found, text = _screen_read(task)
        wave, spare = _waveplates(task, found)
        if "领取奖励" in text and wave is not None:
            break
    # 备用体力和正常波片完全等价（用户 11-30 16:22）：读数只用来提早省一次点击，读不全就照常点确认，由游戏决定；
    # 弹出补充框（gem_add_stamina，上游 use_stamina 同一段写法）时，框上明确读到备用体力 > 0 才用备用体力补；
    # 备用为 0 或读不出就取消——同一个框那时花的是结晶溶剂、星声。
    task.log_info(f"{BOSS_LINE}领奖框：顶栏读到波片 {wave}/240，备用 {spare}")
    if wave is not None and spare is not None and wave + spare < _CLAIM_COST:
        task.log_info(f"{BOSS_LINE}波片 {wave} + 备用 {spare} 不够领一次的 {_CLAIM_COST}，取消")
        task.click_dialog_left_button()
        task.sleep(1)
        return 0
    btn = task.click_dialog_right_button()
    if task.wait_feature("gem_add_stamina", horizontal_variance=0.4, vertical_variance=0.05,
                         time_out=3, settle_time=0.5):
        if not _topup_takes_backup(task, BOSS_LINE):
            # 备用体力为 0 或读不出：这个框点下去花的是结晶溶剂、星声（10-12 15:29、15:31），不点。
            _shot(task, "boss_material_topup_no_backup")
            task.log_info(f"{BOSS_LINE}补充框上备用体力是 0 或读不出，点下去会花结晶溶剂、星声，取消，不点补充")
            task.back(after_sleep=1)
            task.click_dialog_left_button()
            return 0
        task.log_info(f"{BOSS_LINE}游戏弹了备用体力框，动用备用体力")
        task.click_relative(0.70, 0.71, hcenter=True, after_sleep=1)
        task.click_relative(0.70, 0.71, hcenter=True, after_sleep=1)
        task.back(after_sleep=1)
        task.click(btn, after_sleep=1)
        if task.wait_feature("gem_add_stamina", horizontal_variance=0.4, vertical_variance=0.05,
                             time_out=3, settle_time=0.5):
            _shot(task, "boss_material_short")
            task.log_info(f"{BOSS_LINE}备用体力用上了仍不够 {_CLAIM_COST}，取消，不点补充")
            task.back(after_sleep=1)
            task.click_dialog_left_button()
            return 0
    task.info_incr("used stamina", _CLAIM_COST)
    _shot(task, "boss_material_claimed")
    task.log_info(f"{BOSS_LINE}领了一次，花 {_CLAIM_COST} 波片（领之前 {owned}/{need}）")
    if not task.wait_click_ocr(match=re.compile("退出副本"), time_out=15, raise_if_not_found=False, after_sleep=2):
        _shot(task, "boss_material_no_settlement")
        raise RuntimeError(f"{BOSS_LINE}点了确认后没等到结算页的「退出副本」。整屏读到 {_screen_text(task)[:400]}")
    task.wait_in_team_and_world(time_out=120)
    return _CLAIM_COST


# === [okww_files/parts/stamina_daily.py.txt] ===
# -- 体力读数、日常活跃度 5 档核对、战令重试与核心钩子安装 ---------------------------
NO_STAMINA_FLAG = r"C:\ProgramData\ark-relay\state\no-stamina-farm.flag"
_MAX_FARM_RETRIES = 3

# 体力顶栏识别区（与上游 BaseWWTask.get_stamina 同框），把拆碎的「数/数」拼回且读不到时返 -1 而非 0。
STAMINA_BOX = (0.49, 0.0, 0.92, 0.10)
_STAMINA_PAIR = re.compile(r"(\d+)/(\d+)")
_STAMINA_DIALOG_READS = 5   # 领奖框内每 1 秒重读一次，最多 5 次


def _safe_nonneg_int(text) -> "int | None":
    """安全解析十进制非负整数；上标字符（如 `²`）、非十进制或超长串返回 None，绝不抛 ValueError。"""
    if isinstance(text, bool) or text is None:
        return None
    s = str(text).strip()
    if not s or not s.isdecimal():
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _parse_stamina(names):
    """按从左到右的文本块解析 (当前波片, 备用体力)；拼不出「数/数」时返回 None（不当 0）。"""
    names = [str(n).replace(" ", "") for n in names]
    for span in (1, 2, 3):
        for i in range(len(names) - span + 1):
            joined = "".join(names[i:i + span])
            m = _STAMINA_PAIR.search(joined) if span == 1 else _STAMINA_PAIR.fullmatch(joined)
            if m:
                cur = _safe_nonneg_int(m.group(1))
                if cur is None:
                    continue
                left = names[i - 1] if i else ""
                backup = _safe_nonneg_int(left)
                return cur, backup if backup is not None else 0
    return None


def _read_stamina(task, in_dialog):
    reads = _STAMINA_DIALOG_READS if in_dialog else 1
    where = "领奖框" if in_dialog else ""
    for n in range(reads):
        if n:
            task.sleep(1)
        boxes = task.wait_ocr(*STAMINA_BOX, raise_if_not_found=False) or []
        boxes = sorted(boxes, key=lambda b: b.x)
        names = [b.name for b in boxes]
        task.log_info(f"体力读字原文{where}（第 {n + 1} 次）: {names}")
        got = _parse_stamina(names)
        if got:
            return got
    try:
        task.screenshot("stamina_error")
    except Exception:
        pass
    task.log_info(f"体力{where}读了 {reads} 次都没有「数/数」，按没读到处理（-1），不当 0")
    return None


# -- 每日活跃度 5 档宝箱（20/40/60/80/100）逐档点击与已领对勾模板核对 -----------------
DAILY_TIERS = (20, 40, 60, 80, 100)
DAILY_POINTS_LINE = "活跃奖励：活跃度 "
DAILY_OK = "活跃奖励：领完核对通过"
DAILY_FAILED = "活跃奖励没领到："
DAILY_UNCHECKED = "活跃奖励：没有核对，"
_CHEST_DX, _CHEST_DY, _CHEST_D = 0.203, -0.094, 0.218
_CHECKED_MIN = 0.75
_CHECK_N = 20
_CHECK_T = (
    "3+oqMzk2OjQyJyQ1MDAwMDA2r/TkLy8yLiwtNjwlJic+Pj9DPUI+0Cg2NTMqLjIzJiUlJTY6RUhIT870MjAwLTU8"
    "OUImJSUlOz1ARVKe+No4Kik6QDkvLiclKCcrRVBTUPL5UTcsM3BmaHlaW0UtWFxoeYTh82BPNjNvdm2EbmtnY1Ni"
    "aHB5vfaoT00xR2qEdHB3d3JlUGxwdrr053pxQDZKbnH19PK1fmBVd3qU8+x0cWxALDFeaPX09PPweXVedvL1Z2Bi"
    "TSsmMDlF9fjz9fTzknf09qFMQzctKT06ZmlxZ6nx9fXsmPPgcUhsXlM3NUBkeW1neonq9PT3439wW29vYzY7O2Jx"
    "b250fYj29vaAdWl+Z2FjLzA6ZGduanV1fPL1v3JwgW5kaFovMDhoXnBwb2x04ut4cIJvYWxqOC0sNT89PUdPU0vX"
    "UkxJS0RMSDwsNCo5OjAoLDU+MDcyMTs3Njs3Niwvyi0tNzYxMD8+LSwsPDg2LywwMmjvxS0sMDY7MzgsKjc4NC0t"
    "NDFo8g=="
)


def _check_template():
    import base64
    import numpy as np
    raw = np.frombuffer(base64.b64decode(_CHECK_T), dtype=np.uint8)
    return raw.reshape(_CHECK_N, _CHECK_N).astype(float)


def _sample(gray, cx, cy, d, n=_CHECK_N):
    """在灰度图上围绕 (cx, cy) 取边长 d 的 n×n 采样块；越界返回 None。"""
    import numpy as np
    xs = (cx - d / 2 + (np.arange(n) + 0.5) * d / n).astype(int)
    ys = (cy - d / 2 + (np.arange(n) + 0.5) * d / n).astype(int)
    if xs.min() < 0 or ys.min() < 0 or xs.max() >= gray.shape[1] or ys.max() >= gray.shape[0]:
        return None
    return gray[np.ix_(ys, xs)].astype(float)


def _ncc(a, b):
    a = a - a.mean()
    b = b - b.mean()
    den = float((a * a).sum() * (b * b).sum()) ** 0.5
    return float((a * b).sum() / den) if den else 0.0


def tier_labels(boxes, frame_h):
    """从 OCR 框中筛出底部同一行的 20/40/60/80/100 档位坐标 {档位: (cx, cy)}。"""
    got = []
    for b in boxes or []:
        name = str(getattr(b, "name", "")).strip()
        val = _safe_nonneg_int(name)
        if val in DAILY_TIERS:
            got.append((val, b.x + b.width - b.width / len(name), b.y + b.height / 2))
    if not got:
        return {}
    ys = sorted(y for _, _, y in got)
    mid = ys[len(ys) // 2]
    out = {}
    for t, x, y in got:
        if abs(y - mid) <= 0.03 * frame_h and (t not in out or abs(y - mid) < abs(out[t][1] - mid)):
            out[t] = (x, y)
    return out


def tier_step(labels):
    """计算相邻 20 活跃度档位之间的像素步长中位数；不足两档返回 None。"""
    ts = sorted(labels)
    steps = [
        (labels[ts[i + 1]][0] - labels[ts[i]][0]) / ((ts[i + 1] - ts[i]) / 20)
        for i in range(len(ts) - 1)
    ]
    steps = sorted(s for s in steps if s > 0)
    return steps[len(steps) // 2] if steps else None


def chest_at(labels, step, tier):
    x, y = labels[tier]
    return x + _CHEST_DX * step, y + _CHEST_DY * step


def tier_scores(gray, labels, step):
    """计算各档宝箱已领对勾的归一化相关得分 {档位: 分数}。"""
    t_img = _check_template()
    out = {}
    for tier in labels:
        cx, cy = chest_at(labels, step, tier)
        best = -1.0
        for d in (0.200, 0.218, 0.236):
            for ox in (-0.02, -0.01, 0.0, 0.01, 0.02):
                for oy in (-0.02, -0.01, 0.0, 0.01, 0.02):
                    crop = _sample(gray, cx + ox * step, cy + oy * step, d * step)
                    if crop is not None:
                        best = max(best, _ncc(crop, t_img))
        out[tier] = round(best, 2)
    return out


def _gray(task):
    try:
        task.next_frame()
    except Exception:
        pass
    frame = getattr(task, "frame", None)
    if frame is None:
        return None
    return frame.mean(axis=2) if frame.ndim == 3 else frame.astype(float)


def _bar(task):
    """读取活跃度宝箱排的 (labels, step, gray)；被奖励弹窗遮挡时先 ESC 或重开指南页。"""
    for attempt in range(3):
        if attempt == 1:
            task.send_key('esc', after_sleep=1.5)
        elif attempt == 2:
            task.openF2Book('gray_book_quest')
            task.click(0.17, 0.12, after_sleep=1)
        gray = _gray(task)
        boxes = task.ocr(0.2, 0.75, 1.0, 1.0, match=re.compile(r'^(20|40|60|80|100)$'))
        labels = tier_labels(boxes, gray.shape[0] if gray is not None else 1080)
        step = tier_step(labels)
        if gray is not None and step and len(labels) >= 3:
            return labels, step, gray
    return None


def _read_points(task):
    """读取左侧大号活跃度总分（0 或 10~300 的 10 的倍数），过滤任务行碎片与背景白点噪点。"""
    return _points_read(task)[0]


_POINTS_SPECK = "\\s.·•・°,:;'\"`~^*。、，．‘’"
_POINTS_TEXT = re.compile(f"[{_POINTS_SPECK}]*(0|[1-9][0-9]{{1,2}})[{_POINTS_SPECK}]*")


def _points_read(task):
    """返回 (活跃度分数或None, 分数框全部 OCR 原文列表)，取符合规则的最高字框。"""
    boxes = task.ocr(0.19, 0.8, 0.30, 0.93)
    candidates, texts = [], []
    for b in boxes or []:
        text = str(getattr(b, "name", "")).strip()
        texts.append(text)
        m = _POINTS_TEXT.fullmatch(text)
        if not m:
            continue
        val = int(m.group(1))
        if val == 0 or (10 <= val <= 300 and val % 10 == 0):
            candidates.append((val, b))
    if not candidates:
        return None, texts
    return max(candidates, key=lambda item: (getattr(item[1], "height", 0), getattr(item[1], "y", 0)))[0], texts


def _said_boxes(texts):
    """把 OCR 文本块拼成可读中文串，空则返回「什么也没读到」。"""
    return "".join(f"「{t}」" for t in texts) or "什么也没读到"


def _claim_tiers(task):
    """按读到的活跃度把已达标的 20~100 档宝箱逐个点领，并核对每档都出现已领对勾。"""
    bar = _bar(task)
    if bar is None:
        _shot(task, "daily_reward_row_unread")
        task.log_info(f"{DAILY_FAILED}活跃度那一排宝箱没认出来，没法领")
        return
    points, first = _points_read(task)
    again = None
    if points is None and callable(getattr(task, "sleep", None)):
        task.sleep(0.5)
        try:
            task.next_frame()
        except Exception as exc:  # noqa: BLE001
            if TaskDisabledException is not Exception and isinstance(exc, TaskDisabledException):
                raise
        points, again = _points_read(task)
    if points is None:
        _shot(task, "daily_reward_points_unread")
        task.log_info(f"活跃奖励：分数框里读到的原文，第 1 帧 {_said_boxes(first)}，"
                      f"第 2 帧 {_said_boxes(again) if again is not None else '没有再读'}")
        task.log_info(f"{DAILY_FAILED}活跃度的分数没读到，没法领")
        return
    task.log_info(f"{DAILY_POINTS_LINE}{points}")
    due = [t for t in DAILY_TIERS if t <= points]
    labels, step, gray = bar
    scores = tier_scores(gray, labels, step)
    clicked = []
    for _round in range(2):
        todo = [t for t in due if t in labels and scores.get(t, -1) < _CHECKED_MIN]
        if not todo:
            break
        for t in todo:
            cx, cy = chest_at(labels, step, t)
            task.log_info(f"活跃奖励：点 {t} 档宝箱（{cx:.0f},{cy:.0f}）")
            task.click_relative(cx / gray.shape[1], cy / gray.shape[0], after_sleep=2)
            clicked.append(t)
            again = _bar(task)
            if again is None:
                _shot(task, "daily_reward_row_lost")
                task.log_info(f"{DAILY_FAILED}点了 {t} 档宝箱后那一排宝箱认不出来了，没法核对"
                              f"（活跃度 {points}，点过 {'、'.join(map(str, clicked))}）")
                return
            labels, step, gray = again
        scores = tier_scores(gray, labels, step)
    shown = "，".join(f"{t}:{scores.get(t, '无')}" for t in DAILY_TIERS)
    missing = [t for t in due if scores.get(t, -1) < _CHECKED_MIN]
    unclicked = [t for t in missing if t not in clicked]
    unclaimed = [t for t in missing if t in clicked]
    above = [t for t in DAILY_TIERS if t > points and scores.get(t, -1) >= _CHECKED_MIN]
    said = []
    if unclaimed:
        said.append(f"{'、'.join(map(str, unclaimed))} 档点了没领到")
    if unclicked:
        said.append(f"{'、'.join(map(str, unclicked))} 档的数字没认出来，没点")
    if above:
        said.append(f"活跃度读成 {points}，可 {'、'.join(map(str, above))} 档已显示领过，分数读低了，"
                    f"有没有漏点的核对不了")
    if said:
        _shot(task, "daily_reward_unclaimed")
        task.log_info(f"{DAILY_FAILED}{'；'.join(said)}（活跃度 {points}，各档对勾分 {shown}）")
    else:
        if points < 100:
            _shot(task, "daily_reward_short")
        task.log_info(f"{DAILY_OK}（活跃度 {points}，已领 {'、'.join(map(str, due)) or '无'}，各档对勾分 {shown}）")


def _claim_daily_checked(task):
    """打开 F2 活跃度页，先领任务点再走 5 档宝箱逐档核对，最后回到主界面。"""
    task.info_set('current task', 'claim daily')
    try:
        task.openF2Book('gray_book_quest')
    except Exception as exc:
        if not (TaskDisabledException is not Exception and isinstance(exc, TaskDisabledException)):
            _say_if_kicked(task, "领活跃奖励时 F2 指南没打开，")
        raise
    if not task.find_one('boss_proceed', box=task.box_of_screen(0.803, 0.189, 0.960, 0.312)):
        task.log_info('no_boss_proceed, click claim')
        task.click(0.885, 0.250, after_sleep=2)
    try:
        _claim_tiers(task)
    finally:
        task.ensure_main(time_out=10)


# -- 战令（先约电台）：第一次没打开时截图、回大世界再开一次，两次都失败才报红 --------
BATTLE_PASS_LEVEL_BOX = (0.2, 0.13, 0.32, 0.22)
BATTLE_PASS_OK = "战令：页面打开了，点了领取（等级 "
BATTLE_PASS_RETRY = "战令：第一次没打开，回大世界再开一次"
BATTLE_PASS_FAILED = "战令没领到："
BATTLE_PASS_UNCHECKED = "战令：没有重试，"


def _battle_pass_open(task):
    """按住 Alt 点击右上战令图标并等待等级数字出现；无论是否异常必在 finally 松开 Alt。"""
    task.send_key_down('alt')
    try:
        task.sleep(0.05)
        task.click_relative(0.86, 0.05)
    finally:
        task.send_key_up('alt')
    boxes = task.wait_ocr(*BATTLE_PASS_LEVEL_BOX, match=re.compile(r'\d+'), settle_time=1,
                          raise_if_not_found=False)
    if not boxes:
        return None
    first = boxes[0] if isinstance(boxes, (list, tuple)) else boxes
    return str(getattr(first, "name", first)).strip() or "?"


def _claim_battle_pass_checked(task):
    """领战令奖励；首次未打开时截图并回主界面重试一次，两次均未打开则记失败并留证。"""
    task.log_info('battle pass')
    level = _battle_pass_open(task)
    if level is None:
        _shot(task, "battle_pass_unopened_1")
        task.log_info(f"{BATTLE_PASS_RETRY}。整屏读到 {_screen_text(task)[:400]}")
        task.ensure_main()
        level = _battle_pass_open(task)
        if level is None:
            _shot(task, "battle_pass_unopened_2")
            seen = _screen_text(task)[:400]
            task.log_error('can not battle pass, maybe ended')
            task.log_info(f"{BATTLE_PASS_FAILED}战令页开了两次都没读到等级数字"
                          f"（这期战令已经结束，或者页面没打开；截图 battle_pass_unopened_1/2）。整屏读到 {seen}")
            task.ensure_main()
            return
        retried = "（第二次打开的）"
    else:
        retried = ""
    task.click_relative(0.04, 0.3, after_sleep=1)
    task.click_relative(0.68, 0.91, hcenter=True, after_sleep=3)
    task.click_relative(0.04, 0.17, after_sleep=2)
    task.click_relative(0.68, 0.91, hcenter=True, after_sleep=2)
    task.wait_ocr(*BATTLE_PASS_LEVEL_BOX, match=re.compile(r'\d+'),
                  post_action=lambda: task.click(0.68, 0.91, after_sleep=1), settle_time=1,
                  raise_if_not_found=False)
    task.log_info(f"{BATTLE_PASS_OK}{level}）{retried}")
    task.ensure_main()


def _install_battle_pass():
    """挂载战令重试钩子：用结构契约＋签名探针校验，不再比对方法体全文 SHA。"""
    from src.task.DailyTask import DailyTask

    claim = getattr(DailyTask, "claim_battle_pass", None)
    sig_ok = callable(claim) and not _sig_mismatch(claim, lambda self: None)
    contract_err = _probe_contract_hooks(DailyTask, "DailyTask.claim_battle_pass") if sig_ok else ""
    if contract_err:
        _skipped.append({"what": "DailyTask.claim_battle_pass（战令没打开时再开一次）", "why": contract_err})

    @override(DailyTask, "claim_battle_pass")
    def claim_battle_pass(self):
        if not contract_err:
            return _claim_battle_pass_checked(self)
        self.log_info(f"{BATTLE_PASS_UNCHECKED}{contract_err}，照上游领")
        return claim(self)


# -- #217 只读观测（11-30 Gemini A 定：领奖先拿真机画面再设计，不再凭仿真猜）--------------------------------
# STATUS: PILOT｜created 2026-11-30｜review_by 2026-12-04
# problem：领奖重做卡在四件只有真机画面才能定的事：宝箱 F 刚出现时宝箱图标多高；宝箱和声骸同在列表时谁排第一；
#   列表多一项时选中框回不回顶上；单行滚轮会不会拉镜头（最后这件只读看不到，上游单行不滚）。
# kill_if：明早鸣潮早班拍回的图答出前三件就撤（连同游戏机上的 obs217 截图一起清）；或者发现它让哪一趟漏领、卡住、变慢，当场撤。
# 做法：只留画面，不改上游任何一步——不多按 F、不滚轮、不多走、不在任务线程里写图。
#   走去宝箱途中（上游 walk_to_treasure 里）：上游自己找到 F 时，复制一份当前画面、记下 F 的位置（几毫秒，不找图标、不写日志）；
#     F 位置变了才再留；上游找 F 但读字没过、走了 2 秒以上时，每隔 1 秒留一张（字读不出的情况）。
#   调用方紧接着按 F（pick_f）时：按之前、按之后（上游按完本来就等 1 秒）各留一张。
#   这些都在调用方按完 F 以后才交给上游的截图线程存盘（screenshot(name, frame=…)），再写一行日志；存不下只记一句，不拿别的画面顶替。
# 每个 OK-WW 进程最多观测 _OBS217_WALKS 趟，每趟最多 _OBS217_MAX 张。观测本身出错一律吞掉，只有停任务照抛。
_OBS217_WALKS = 3
_OBS217_MAX = 7
_OBS217_GAP_S = 1.0
_OBS217_UNTIL = "2026-12-04"        # 试点到期：这天以后不再观测（钩子还挂着也只是原样转调上游）
_obs217_left = {"walks": _OBS217_WALKS}


def _obs217_cached_frame(task):
    """走路途中取画面：只拿框架里上游刚判过的那一帧，绝不当场抓新帧。
    ok-script 的滚轮、按键会把缓存的画面清掉，这时再读 task.frame 会当场抓一帧（最长等 6 秒），而移动键还按着、人会多走。
    executor._last_frame 在抓帧时赋值、清画面时不清，正是上游刚做过找 F、读字的那一帧（滚轮之前的画面）；
    没有这个属性就退到 executor.nullable_frame()（有就给、没有不抓）；都拿不到返回 None，只记一句。"""
    ex = getattr(task, "executor", None)
    frame = getattr(ex, "_last_frame", None)
    if frame is None:
        nullable = getattr(ex, "nullable_frame", None)
        frame = nullable() if callable(nullable) else None
    return frame


def _obs217_keep(task, tag, f=None, walking=True):
    """复制一份画面留着（不存盘、不找图标、不写日志）。走路途中（walking）只用缓存的那一帧，不抓新帧；
    按 F 前后（人已停下）用 task.frame。"""
    obs = getattr(task, "_ark_obs217", None)
    if not obs or len(obs["frames"]) >= _OBS217_MAX:
        return
    try:
        frame = _obs217_cached_frame(task) if walking else getattr(task, "frame", None)
        fbox = None if f is None else (getattr(f, "x", "?"), getattr(f, "y", "?"), getattr(f, "width", "?"), getattr(f, "height", "?"))
        obs["frames"].append((f"obs217_w{obs['walk']}_{len(obs['frames']) + 1}_{tag}",
                              frame.copy() if hasattr(frame, "copy") else frame, fbox, round(time.time() - obs["start"], 2)))
        obs["at"] = time.time()
    except TaskDisabledException:
        raise
    except Exception:  # noqa: BLE001 - 观测出错不影响上游
        pass


def _obs217_on_f(task, f, target_text):
    obs = getattr(task, "_ark_obs217", None)
    if not obs or obs["phase"] != "walk":
        return
    now = time.time()
    if f:
        fy = getattr(f, "y", None)
        if fy != obs["fy"]:
            obs["fy"] = fy
            _obs217_keep(task, "F", f)
    elif target_text and now - obs["start"] >= 2.0 and now - obs["at"] >= _OBS217_GAP_S and obs["waits"] < 2:
        obs["waits"] += 1
        _obs217_keep(task, "wait")


def _obs217_flush(task):
    """调用方按完 F 以后：交给上游的截图线程存盘，写一行日志，关掉这一趟的观测。"""
    obs, task._ark_obs217 = getattr(task, "_ark_obs217", None), None
    if not obs or not obs["frames"]:
        return
    saved = []
    for name, frame, fbox, at in obs["frames"]:
        try:
            if frame is None:
                raise RuntimeError("这一刻没有现成画面，没有当场去抓")
            task.screenshot(name, frame=frame)
            saved.append(f"{name}（{at} 秒，F {fbox if fbox else '-'}）")
        except TaskDisabledException:
            raise
        except Exception as exc:  # noqa: BLE001
            saved.append(f"{name} 没存下（{exc!r}）")
    try:
        task.log_info(f"#217 观测第 {obs['walk']} 趟：" + "；".join(saved))
    except TaskDisabledException:
        raise
    except Exception:  # noqa: BLE001
        pass


# -- #223 领奖交互列表下滚选行与防越箱兜底（真机 09:21:17 静静聆听占首行＋越箱丢失实证） --------------------
_CLAIM_TEXT_RE = re.compile(r"领取|領取|Claim", re.IGNORECASE)


def _align_f_target_row(task, f, target_text, upstream_find_f=None):
    """确认 F 右侧文字框命中的 target_text 位于当前高亮首行；若落到第 2 行起（如静静聆听占首行），
    用与 OK-WW 上游 post_message/pynput 符号一致的滚轮向下（-1）切到目标行，避免越箱后漏领。"""
    if not target_text or not f or not hasattr(f, "copy") or not hasattr(f, "height"):
        return f
    ocr_fn = getattr(task, "ocr", None)
    scroll_fn = getattr(task, "scroll_relative", None)
    if not callable(ocr_fn) or not callable(scroll_fn):
        return f
    box = f.copy(
        x_offset=f.width * 5.2,
        width_offset=f.width * 6,
        height_offset=4.5 * f.height,
        y_offset=-0.8 * f.height,
        name="search_text_box",
    )
    hits = ocr_fn(box=box, match=target_text)
    if not hits:
        return None
    row1_max_y = box.y + f.height * 1.1
    if hits[0].y <= row1_max_y:
        return f
    prev_y = hits[0].y
    direction = -1
    sleep_fn = getattr(task, "sleep", None)
    for step in range(3):
        scroll_fn(0.5, 0.5, direction)
        if callable(sleep_fn):
            sleep_fn(0.25)
        new_hits = ocr_fn(box=box, match=target_text)
        if not new_hits:
            return None
        cur_y = new_hits[0].y
        if cur_y <= row1_max_y:
            try:
                task.log_info("宝箱交互列表有前置项，已滚轮下切选中目标项")
            except Exception:
                pass
            return (upstream_find_f(task, target_text=None) if callable(upstream_find_f) else f) or f
        if step == 0 and direction == -1 and cur_y >= prev_y - 2:
            direction = 1
        prev_y = cur_y
    return f


def _is_claim_dialog_open(task):
    """按完领取交互键后核对领奖弹框是否真的打开（离开大世界或出现单/双倍确认按钮）。"""
    in_world = getattr(task, "in_team_and_world", None)
    if callable(in_world) and not in_world():
        return True
    find_one = getattr(task, "find_one", None)
    if callable(find_one):
        try:
            if find_one(_CONFIRM_BTNS, horizontal_variance=0.1, vertical_variance=0.1):
                return True
        except Exception:
            pass
    return not callable(in_world)


def _install_hooks():
    """挂载日常、刷体力、周本进本与 4C 声骸核心钩子。"""
    global logger, TaskDisabledException, CharRevivedException, _ArkStop
    from ok import Logger
    from ok import TaskDisabledException as _TDE
    from src.task.BaseCombatTask import CharRevivedException as _CRE
    from src.task.BaseWWTask import BaseWWTask
    from src.task.DailyTask import DailyTask
    from src.task.FarmEchoTask import FarmEchoTask
    from src.task.ForgeryTask import ForgeryTask
    from src.task.SimulationTask import SimulationTask
    from src.task.TacetTask import TacetTask

    logger = Logger.get_logger("ark_overrides")
    TaskDisabledException, CharRevivedException = _TDE, _CRE
    _ArkStop = type("ArkStop", (_TDE,), {"__doc__": "周本/刷声骸失败收尾专用异常（由 FarmEchoTask.run 转为 ArkStopped）。"})
    # 保持任务日志输出英文原文（不经 ok.BaseTask.tr 翻成中文），避免 AUTO-MAS 漏判 Daily Task Completed。
    BaseWWTask.tr = lambda self, message: message

    # -- 4C 刷声骸/周本：限制连续失败次数，主动停机按失败收尾 --------------------
    farm_run = FarmEchoTask.run

    @override(FarmEchoTask, "run")
    def run(self, retries=3):
        self._ark_depth = getattr(self, "_ark_depth", 0) + 1
        outer = self._ark_depth == 1
        if outer:
            self._ark_failed = None
        try:
            if self._ark_depth > _MAX_FARM_RETRIES:
                self.log_info(f"连续 {_MAX_FARM_RETRIES} 次失败，退出本次任务，不再重试")
                _end_failed(self, f"连续 {_MAX_FARM_RETRIES} 次失败，退出本次任务，不再重试")
            got = farm_run(self, retries)
        except _ArkStop:
            if not outer:
                raise
            got = None
        finally:
            self._ark_depth -= 1
        why = getattr(self, "_ark_failed", None) if outer else None
        if why:
            self._ark_failed = None
            self.log_error(f"{FAILED_MARK}{why}")
            raise ArkStopped(why)
        return got

    # -- 4C 刷声骸：大世界复活后留在原地接着刷，副本内复活照上游退本重传 ----------
    farm_combat = FarmEchoTask.combat_once

    @override(FarmEchoTask, "combat_once")
    def combat_once(self, *a, **kw):
        try:
            return farm_combat(self, *a, **kw)
        except CharRevivedException:
            if not getattr(self, "is_revived", False):
                raise
            self.log_info("刷声骸模式：复活成功，接着刷下一趟")
            return None

    # -- 周本进本前：读本周剩余次数与 Boss 名称，0/3 跳过、回读不对立刻停机 --------
    pick_level = FarmEchoTask.click_configured_boss_level

    @override(FarmEchoTask, "click_configured_boss_level")
    def click_configured_boss_level(self):
        if not _weekly(self) or farming_echoes():
            return pick_level(self)
        _shot(self, "weekly_remaining")
        now = raw = None
        for n in range(_LEFT_REREADS + 1):      # 读不到隔 0.7 秒重读，最多 3 次
            if n:
                self.sleep(0.7)
            left = None
            try:
                left = raw = self.ocr(box=self.box_of_screen(0.58, 0.80, 0.98, 0.90))
                self.log_info(f"周本本周剩余次数原文: {left}")
            except Exception as exc:
                raw = f"读不出（{exc!r}）"
            now = _weekly_left(" ".join(str(b) for b in (left or [])))
            if now is not None:
                break
        self._ark_weekly_left = now
        before, self._ark_claim_before = getattr(self, "_ark_claim_before", None), None
        if before is not None:
            _readback(self, before, now, raw)
        if now is None:
            # 读不到次数不停：照常进本，只是这一趟领完不做回读核对；最多多打一趟没奖励的，不花资源。
            _shot(self, "weekly_left_unread")
            self.log_info(f"周本：选等级页上重读 {_LEFT_REREADS} 次还没读到本周剩余次数，照常进本，这一趟不做回读核对。"
                          f"读到 {raw}")
        if now == 0:
            self.log_info("本周周本次数已领满（0/3），不进本，跳过")
            try:
                self.ensure_main(time_out=30)
            except Exception:
                pass
            raise TaskDisabledException()
        try:
            name = self.ocr(box=self.box_of_screen(0.62, 0.13, 0.86, 0.20))
            self.log_info(f"周本名称原文: {name}")
        except Exception:
            pass
        return pick_level(self)

    # -- 周本单人挑战：拦截「无法获取奖励」弹窗，绝不勾选不再提示或白打 -----------
    solo_challenge = getattr(FarmEchoTask, "click_solo_challenge", None)

    @override(FarmEchoTask, "click_solo_challenge")
    def click_solo_challenge(self):
        if not _weekly(self) or farming_echoes():
            return solo_challenge(self)
        self.click(0.880, 0.911, after_sleep=2)
        up = self.wait_until(lambda: self.find_one(_CONFIRM_BTNS, horizontal_variance=0.1,
                                                   vertical_variance=0.1),
                             time_out=_SOLO_DIALOG_WAIT, raise_if_not_found=False)
        if not up:
            return None
        found, text = _screen_read(self)
        if "结晶波片不足" not in text and "无法获取奖励" not in text:
            self.click_dialog_left_button()
            self.sleep(1)
            _skip_round(self, "solo_dialog_unknown",
                        f"周本：点单人挑战后弹出认不出的对话框，不点确认，点取消、跳过这次周本。整屏读到 {text[:400]}")
        # 游戏只在波片连同备用体力都不够领一次时才弹这个提醒（上游 FarmEchoTask.click_solo_challenge 的注释）。
        # 按游戏的意思：点取消、跳过这次周本，免得白打一场。顶栏读数只写进日志，读不全也照样这么办，不停整个任务。
        wave, spare = _waveplates(self, found)
        self.log_info(f"结晶波片不足，取消并跳过本次周本（单人挑战后游戏提醒「无法获取奖励」；顶栏读到波片 {wave}，备用 {spare}）")
        _shot(self, "nowave_dialog")
        self.click_dialog_left_button()
        self.sleep(1)
        _skip_short(self)

    # -- 强敌经图鉴进本时按配置的 Boss Level 选等级 ------------------------------
    def boss_challenge_level(self):
        level = str(self.config.get("Boss Level", "80"))
        kind, text = None, ""
        for n in range(_LEVEL_PAGE_LOOKS):
            if n:
                self.sleep(1)
            text = _screen_text(self)
            if "推荐等级" in text or "单人挑战" in text:
                kind = "level"
                break
            if self.find_one("team_start_challenge"):
                kind = "team"
                break
        if kind != "level":
            what = "队伍界面（没有选等级页）" if kind == "team" else "认不出的画面"
            self.log_info(f"{BOSS_LEVEL_LINE}前往后是{what}，不选等级，按游戏记住的等级进（设置 Lv.{level}）。"
                          f"整屏读到 {text[:400]}")
            return
        try:
            listed = " ".join(str(b) for b in (self.ocr(box=self.box_of_screen(0.030, 0.113, 0.323, 0.660)) or []))
        except Exception as exc:  # noqa: BLE001
            listed = f"读不出（{exc!r}）"
        try:
            pick_level(self)
        except Exception as exc:  # noqa: BLE001
            self.log_info(f"{BOSS_LEVEL_LINE}选等级页上没找到 Lv.{level}（{exc}），按游戏记住的等级进。读到 {listed[:300]}")
        else:
            self.log_info(f"{BOSS_LEVEL_LINE}选等级页点了 Lv.{level}。读到 {listed[:300]}")
        self.sleep(1)
        if solo_challenge is not None:
            solo_challenge(self)
        else:
            self.click(0.880, 0.911, after_sleep=2)

    @override(FarmEchoTask, "click_team_challenge", contract="FarmEchoTask.click_team_challenge")
    def click_team_challenge(self):
        # 把上游的「点开启挑战＋盲点确认」拆开：先确保单人挑战接住；开启挑战后若出未知框，点取消再开，连续 3 回才停。
        if self.config.get("Teleport to Boss") == "Boss Challenge" and getattr(self, "_ark_boss_teleport", False):
            boss_challenge_level(self)
        _confirm_solo(self)
        for attempt in range(1, _CHALLENGE_TRIES + 1):
            try:
                self.wait_click_feature("team_start_challenge", raise_if_not_found=True,
                                        click_after_delay=0.5, after_sleep=1)
            except Exception:
                seen = []
                try:
                    seen = self.ocr(box=self.box_of_screen(0.0, 0.0, 1.0, 1.0)) or []
                except Exception:
                    pass
                try:
                    self.screenshot("no_start_btn")
                    self.log_info(f"找不到开启挑战，整屏读到: {seen}")
                except Exception:
                    pass
                raise
            dialog = None
            for n in range(_CHALLENGE_LOOKS):
                if n:
                    self.sleep(1)
                after = self.ocr(box=self.box_of_screen(0.20, 0.35, 0.80, 0.60)) or []
                if after or not n:
                    self.log_info(f"开启挑战后读到（第 {n + 1} 次）: {after}")
                dialog = self.find_one(_CONFIRM_BTNS, horizontal_variance=0.1, vertical_variance=0.1)
                if dialog is None and self.in_team_and_world():
                    break
            if dialog is None:
                return
            # 弹出认不出的框（断网重试、公告这类）：绝不点确认；点取消关掉，截图记全文，再开一次。连续 3 回都这样才停。
            text = _screen_text(self)
            if attempt >= _CHALLENGE_TRIES:
                _stop(self, "challenge_dialog_unknown",
                      f"开启挑战后连续 {attempt} 次弹出认不出的对话框，都点了取消，不点确认，停下。整屏读到 {text[:600]}")
            _shot(self, f"challenge_dialog_unknown_{attempt}")
            self.log_info(f"开启挑战后弹出认不出的对话框（第 {attempt} 次），不点确认，点取消再开一次。整屏读到 {text[:300]}")
            self.click_dialog_left_button()
            self.sleep(1)

    # -- 体力读数：数/数读不到返回 -1（绝不当成 0 导致只花 60 停刷） ---------------
    @override(BaseWWTask, "get_stamina", contract="BaseWWTask.get_stamina")
    def get_stamina(self):
        in_dialog = sys._getframe(1).f_code.co_name == "use_stamina"
        got = _read_stamina(self, in_dialog)
        current, back_up = got if got else (-1, -1)
        self.info_set("current_stamina", current)
        self.info_set("back_up_stamina", back_up)
        return current, back_up, (current + back_up if got else -1)

    # -- 无音区结算页留一张截图，供日报与复盘查验掉落 -----------------------------
    tacet_stamina = TacetTask.use_stamina

    @override(TacetTask, "use_stamina")
    def use_stamina(self, *a, **kw):
        can_continue, used = tacet_stamina(self, *a, **kw)
        if not can_continue:
            try:
                self.screenshot("tacet_drops")
            except Exception:
                pass
        return can_continue, used

    # -- 日常：把附加任务（含周本与聚落）提前到刷体力之前，且一趟只跑一次 ---------
    farm_called = {"ran": False}
    daily_run = DailyTask.run

    @override(DailyTask, "run")
    def daily(self):
        self._ark_additional_ran = False
        self._ark_kicked = False
        farm_called["ran"] = False
        return daily_run(self)

    open_daily = DailyTask.open_daily

    @override(DailyTask, "open_daily")
    def open_daily_first(self):
        if not getattr(self, "_ark_additional_ran", False):
            try:
                self.run_additional_tasks()
            except TaskDisabledException:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log_error(f"附加任务出错，不拖垮当趟日常: {exc}", exception=exc)
                try:
                    self.screenshot("additional_tasks_error")
                except Exception:
                    pass
        got = open_daily(self)
        self._ark_daily_read = got
        return got

    run_additional = DailyTask.run_additional_tasks

    @override(DailyTask, "run_additional_tasks")
    def run_additional_tasks(self):
        # Upstream calls this as the last statement of run(). We call it early, from
        # open_daily; this makes their trailing call a no-op instead of a second run.
        if getattr(self, "_ark_additional_ran", False):
            return None
        self._ark_additional_ran = True
        return run_additional(self)

    # -- 刷体力钩子：禁用标记生效时不花波片；培养目标标记在时专刷强敌；默认刷到空 --
    def _farm_hook(cls, name):
        original = getattr(cls, name)

        def hooked(self, *a, **kw):
            if os.path.exists(NO_STAMINA_FLAG):
                farm_called["ran"] = True
                self.log_info("刷体力已禁用（标记文件在），这一趟不花波片")
                return None
            farm_called["ran"] = True
            kw.pop("daily", None)
            kw.pop("used_stamina", None)
            if cls is TacetTask and os.path.exists(BOSS_MATERIAL_FILE):
                try:
                    got = _boss_material(self)
                    self.log_info(f"{BOSS_LINE}这趟结束（{got}），无音区不刷（标记文件在）")
                except TaskDisabledException:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.log_error(f"{BOSS_LINE}出错，剩下的体力不刷（无音区关着）: {exc}", exception=exc)
                    try:
                        self.ensure_main(time_out=180)
                    except Exception:  # noqa: BLE001
                        pass
                return None
            return original(self, *a, **kw)

        override(cls, name)(hooked)

    _farm_hook(TacetTask, "farm_tacet")
    _farm_hook(ForgeryTask, "farm_forgery")
    _farm_hook(SimulationTask, "farm_simulation")

    # -- #217 只读观测 ＋ #223 宝箱对齐防越箱：保留观测语义，修复错向滚轮与冲过宝箱不自恢复 -------------
    upstream_walk_to_treasure = getattr(BaseWWTask, "walk_to_treasure", None)
    upstream_find_f = getattr(BaseWWTask, "find_f_with_text", None)
    upstream_pick_f = getattr(BaseWWTask, "pick_f", None)

    @override(BaseWWTask, "walk_to_treasure")
    @refuse("" if callable(upstream_walk_to_treasure) else "上游没有走去宝箱的方法了")
    def walk_to_treasure(self, send_f=True, raise_if_not_found=True):
        if getattr(self, "_ark_obs217", None):
            _obs217_flush(self)                 # 上一趟没等到按 F：先存掉
        if _obs217_left["walks"] > 0 and time.strftime("%Y-%m-%d") <= _OBS217_UNTIL:
            _obs217_left["walks"] -= 1
            now = time.time()
            self._ark_obs217 = {"walk": _OBS217_WALKS - _obs217_left["walks"], "phase": "walk", "start": now,
                                "at": now, "fy": None, "waits": 0, "frames": []}
        try:
            real_walk = bool(send_f) and all(
                callable(getattr(self, m, None))
                for m in ("walk_to_box", "find_treasure_icon", "find_f_with_claim_text", "walk_until_f", "sleep")
            )
            if not real_walk:
                self._ark_after_treasure_walk = None
                return upstream_walk_to_treasure(self, send_f=send_f, raise_if_not_found=raise_if_not_found)
            try:
                self.log_info(self.tr("start walk_to_treasure"))
            except Exception:
                self.log_info("开始走向宝箱")
            if not self.walk_to_box(self.find_treasure_icon, end_condition=self.find_f_with_claim_text):
                if not self.walk_to_box(self.find_treasure_icon, end_condition=self.find_f_with_text):
                    raise Exception("can not walk to treasure!")
            self.sleep(0.3)
            found = self.find_f_with_claim_text() or self.find_f_with_text()
            if not found:
                if not self.walk_until_f(
                    direction="w",
                    time_out=2,
                    backward_time=0.8,
                    target_text=[_CLAIM_TEXT_RE],
                    raise_if_not_found=False,
                ):
                    self.walk_until_f(
                        direction="w",
                        time_out=2,
                        backward_time=0.8,
                        raise_if_not_found=raise_if_not_found,
                    )
            self.sleep(0.3)
            self._ark_after_treasure_walk = time.time()
            return None
        except BaseException:
            self._ark_after_treasure_walk = None
            _obs217_flush(self)                 # 这一趟没走成（停任务、倒下、超时）：留下的照样存，异常原样往外抛
            raise
        finally:
            obs = getattr(self, "_ark_obs217", None)
            if obs:
                obs["phase"] = "after"          # 等调用方按 F，按前按后再各留一张

    @override(BaseWWTask, "find_f_with_text")
    @refuse("" if callable(upstream_find_f) else "上游没有找交互键的方法了")
    def find_f_with_text(self, target_text=None):
        has_real_ui = (
            bool(target_text)
            and callable(getattr(self, "ocr", None))
            and callable(getattr(self, "scroll_relative", None))
            and callable(getattr(self, "find_one", None))
        )
        if has_real_ui:
            f = upstream_find_f(self, target_text=None)
            if f:
                f = _align_f_target_row(self, f, target_text, upstream_find_f=upstream_find_f)
        else:
            f = upstream_find_f(self, target_text=target_text)
        _obs217_on_f(self, f, target_text)
        return f

    @override(BaseWWTask, "pick_f")
    @refuse("" if callable(upstream_pick_f) else "上游没有按交互键的方法了")
    def pick_f(self, handle_claim=True):
        obs = getattr(self, "_ark_obs217", None)
        after_ts = getattr(self, "_ark_after_treasure_walk", None)
        self._ark_after_treasure_walk = None
        after_treasure = bool(after_ts and (time.time() - after_ts) <= 15.0)
        can_retry_claim = (
            after_treasure
            and not handle_claim
            and all(
                callable(getattr(self, m, None))
                for m in ("walk_to_box", "find_treasure_icon", "find_f_with_claim_text", "walk_until_f", "in_team_and_world")
            )
        )

        def _run_pick():
            if not can_retry_claim:
                return upstream_pick_f(self, handle_claim=handle_claim)
            got = None
            for attempt in (1, 2):
                f = self.find_f_with_claim_text()
                if not f:
                    self.walk_until_f(
                        direction="w",
                        time_out=1.5,
                        backward_time=0.8,
                        target_text=[_CLAIM_TEXT_RE],
                        raise_if_not_found=False,
                    )
                    if not self.find_f_with_claim_text():
                        self.walk_to_box(self.find_treasure_icon, end_condition=self.find_f_with_claim_text, time_out=12)
                got = upstream_pick_f(self, handle_claim=handle_claim)
                if _is_claim_dialog_open(self):
                    return got
                if attempt == 1:
                    self.log_info("按交互键后未弹出领奖框，重试回找宝箱并对齐领取奖励")
            return got

        if not obs or obs["phase"] != "after":
            return _run_pick()
        _obs217_keep(self, "before", walking=False)
        try:
            got = _run_pick()
            _obs217_keep(self, "after", walking=False)   # 上游按完 F 本来就等 1 秒，这一张是按完 1 秒后的画面
            return got
        finally:
            _obs217_flush(self)

    # -- 活跃度总分读取：用 _read_points 取代上游误读碎片与 >100 截断 -------------
    @override(DailyTask, "get_total_daily_points", contract="DailyTask.get_total_daily_points")
    def get_total_daily_points(self):
        points = _read_points(self)
        if points is None:
            points = 0
        self.info_set('total daily points', points)
        return points

    # -- 领活跃奖励前按「刷到空」补刷体力，再走 5 档宝箱逐档核对 ------------------
    claim_daily = getattr(DailyTask, "claim_daily", None)
    claim_sig_ok = callable(claim_daily) and not _sig_mismatch(claim_daily, lambda self: None)
    claim_contract_err = _probe_contract_hooks(DailyTask, "DailyTask.claim_daily") if claim_sig_ok else ""
    if claim_contract_err:
        _skipped.append({"what": "DailyTask.claim_daily（活跃奖励逐档领、领完核对）", "why": claim_contract_err})

    @override(DailyTask, "claim_daily")
    def claim_daily_after_farm(self):
        if not farm_called["ran"]:
            used, ready = getattr(self, "_ark_daily_read", None) or ("?", "?")
            self.log_info(f"上游这趟不刷体力（已用 {used}/180，活跃度满 {ready}），"
                          f"按「刷到空」把剩下的体力刷掉")
            try:
                target = self.config.get('Which to Farm', self.support_tasks[0])
                if target == self.support_tasks[0]:
                    self.get_task_by_class(TacetTask).farm_tacet(config=self.config)
                elif target == self.support_tasks[1]:
                    self.get_task_by_class(ForgeryTask).farm_forgery(config=self.config)
                else:
                    self.get_task_by_class(SimulationTask).farm_simulation(config=self.config)
                self.sleep(4)
            except TaskDisabledException:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log_error(f"补刷体力出错，照常领日常奖励: {exc}", exception=exc)
                _say_if_kicked(self, "补刷体力出错时，")
                try:
                    self.screenshot("leftover_farm_error")
                    self.ensure_main(time_out=180)
                except Exception:
                    pass
        if not claim_contract_err:
            return _claim_daily_checked(self)
        self.log_info(f"{DAILY_UNCHECKED}{claim_contract_err}，照上游点 100 档")
        return claim_daily(self)


# === [okww_files/parts/echo_nest.py.txt] ===
# -- 残象聚落（梦枢天罗 + 落渊南丘）：只刷指定点位、动态读分母与防死循环拉黑 --------
ONLY_NESTS = "Only Farm These Nests"
KNOWN_DENOMINATORS_KEY = "Known Nest Denominators"
# 中继写入的母本指路文件路径：ok-script 启动加载 configs/ 时会清掉非默认键，必须回读母本。
MASTER_POINTER = r"C:\ProgramData\ark-okww-master.txt"
NEST_LIST_TIMEOUT = 15      # 等待点位列表渲染出计数数字的最长秒数
NEST_ROW_SPAN = 4           # 名称与对应计数允许的最大行高跨度
_DEFAULT_DENOMINATORS = ("24", "36", "48", "41")
# 兼容默认常量名；运行期优先从本地配置与上游 find_nest 源码动态读取，读不到再回退此默认值。
_KNOWN_DENOMINATORS = _DEFAULT_DENOMINATORS
_NEST_TOP_BASELINE = 0.25
NEST_COUNT_UNREAD = "指定点位的名字读到了，计数没读到"
NEST_ADAPTED = "只刷指定点位的过滤是按 OK-WW 新版适配装上的"
NEST_NAME_LINE = "nightmare nest: nest name: "
NEST_GAVE_UP_LINE = "nightmare nest: 传送两次都不过去，这一轮不打了 "
_NEST_TOP_RE = re.compile(r"self\.ocr\(\s*0\.35\s*,\s*(0?\.\d+)\s*,\s*1\s*,\s*0\.96")


def _upstream_nest_top(fn) -> "float | None":
    """从上游 find_nest 源码提取点位列表识字区上沿；读不到或越界返回 None（绝不瞎猜）。"""
    try:
        m = _NEST_TOP_RE.search(inspect.getsource(fn))
    except (OSError, TypeError):
        return None
    try:
        top = float(m.group(1)) if m else None
    except ValueError:
        return None
    return top if top is not None and 0.0 < top < 0.6 else None


def _parse_pos_int_str(raw) -> "str | None":
    """把单项安全规范为正整数十进制串；布尔、None、上标字符（如 `²`）、超长串或 `<= 0` 一律返回 None。"""
    if isinstance(raw, bool) or raw is None:
        return None
    s = str(raw).strip()
    if not s or not s.isdecimal():
        return None
    try:
        val = int(s)
    except ValueError:
        return None
    return str(val) if val > 0 else None


def _parse_denominators(raw) -> "tuple[str, ...]":
    """把配置值（列表/元组/集合或逗号分隔文本）规范化为去重后的正整数数字串元组。"""
    if raw is None or isinstance(raw, bool):
        return ()
    items = re.split(r"[,，;/\s]+", raw) if isinstance(raw, str) else (
        list(raw) if isinstance(raw, (list, tuple, set)) else []
    )
    out = []
    for item in items:
        if (s := _parse_pos_int_str(item)) is not None and s not in out:
            out.append(s)
    return tuple(out)


def _upstream_nest_denominators(fn, cls=None) -> "tuple[str, ...]":
    """优先从上游 NightmareNestTask 类属性或 find_nest AST 中提取合法分母列表，读不到返空元组。"""
    if cls is not None:
        for attr in ("KNOWN_DENOMINATORS", "NEST_DENOMINATORS", "known_denominators"):
            got = _parse_denominators(getattr(cls, attr, None))
            if got:
                return got
    try:
        src = inspect.getsource(fn)
        tree = ast.parse(textwrap.dedent(src))
    except (OSError, TypeError, SyntaxError, ValueError):
        return ()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        if not any(isinstance(op, ast.In) for op in node.ops):
            continue
        left_is_denom = isinstance(node.left, ast.Name) and "denom" in node.left.id.lower()
        for comp in node.comparators:
            if not isinstance(comp, (ast.List, ast.Tuple, ast.Set)):
                continue
            vals = []
            all_num = True
            for elt in comp.elts:
                if isinstance(elt, ast.Constant) and (s := _parse_pos_int_str(elt.value)) is not None:
                    if s not in vals:
                        vals.append(s)
                    continue
                all_num = False
                break
            if all_num and vals and (left_is_denom or len(vals) >= 2):
                return tuple(vals)
    return ()


def _install_nest():
    """挂载残象聚落定向过滤、计数未涨防死循环拉黑、传送失败自动补试一次与截图留证钩子。"""
    from src.task.NightmareNestTask import NestTarget, NightmareNestTask

    upstream_find = getattr(NightmareNestTask, "find_nest", None)
    top = _upstream_nest_top(upstream_find)
    top_unread = "" if top is not None else (
        "上游梦魇巢穴定位里读不到点位列表识字区的上沿（写法变了，或读到的值不在 0 到 0.6 之间），"
        "不拿猜的值去点，这一轮不刷巢穴")
    upstream_denoms = _upstream_nest_denominators(upstream_find, NightmareNestTask)

    def _read_nest_json(path):
        try:
            got = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
            return got if isinstance(got, dict) else {}
        except Exception:  # noqa: BLE001 - 文件缺失或损坏按未配置处理
            return {}

    def _read_only(path):
        return str(_read_nest_json(path).get(ONLY_NESTS) or "").strip()

    def _master_dir_path():
        try:
            master = pathlib.Path(MASTER_POINTER).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return pathlib.Path(master) if master else None

    def known_denominators(self) -> "tuple[str, ...]":
        """合法残象聚落分母：优先本地配置 → 上游 NightmareNestTask 定义 → 现役默认值。"""
        cfg_val = _parse_denominators(self.config.get(KNOWN_DENOMINATORS_KEY))
        if cfg_val:
            return cfg_val
        if mdir := _master_dir_path():
            cfg_val = _parse_denominators(_read_nest_json(mdir / "NightmareNestTask.json").get(KNOWN_DENOMINATORS_KEY))
            if cfg_val:
                return cfg_val
        cfg_val = _parse_denominators(
            _read_nest_json(pathlib.Path(os.getcwd()) / "configs" / "NightmareNestTask.json").get(KNOWN_DENOMINATORS_KEY)
        )
        if cfg_val:
            return cfg_val
        return upstream_denoms or _DEFAULT_DENOMINATORS

    def only_names(self):
        """读取指定要刷的残象聚落名（依次查运行配置 → 母本 → configs 目录），全空则报错。"""
        raw, src = (self.config.get(ONLY_NESTS) or "").strip(), "运行中的设置"
        if not raw:
            if mdir := _master_dir_path():
                raw, src = _read_only(mdir / "NightmareNestTask.json"), "母本"
        if not raw:
            raw, src = _read_only(pathlib.Path(os.getcwd()) / "configs" / "NightmareNestTask.json"), "configs 目录"
        names = [n.strip() for n in re.split(r"[,，]", raw) if n.strip()]
        if getattr(self, "_ark_only_logged", None) != names:
            self._ark_only_logged = names
            if names:
                self.log_info(f"nightmare nest: 只刷 {names}（设置来自{src}）")
            else:
                self.log_error("nightmare nest: 没有「只刷指定点位」的设置，会按上游行为刷全部点位；"
                               "母本、configs 目录和运行中的设置里都没有", notify=True)
        return names

    def wanted_rows(self):
        """读取指定点位名称所在的纵坐标列表；未配置指定点位时返回 None。"""
        names = only_names(self)
        if not names:
            return None
        for _ in range(NEST_LIST_TIMEOUT):
            if self.ocr(0.35, top, 1, 0.96, match=self.count_re):
                break
            self.sleep(1)
        boxes = self.ocr(0.35, top, 1, 0.96)
        self._ark_nest_raw = [(b.name, round(b.y)) for b in boxes]
        rows = [b.y + b.height / 2 for name in names for b in boxes
                if name in (b.name or "")]
        self._ark_nest_named_rows = [((b.name or "").strip(), b.y + b.height / 2)
                                     for name in names for b in boxes if name in (b.name or "")]
        if rows:
            self._ark_nest_seen = True
        else:
            self._ark_nest_missed = [b.name for b in boxes]
        return rows

    def beside(count_box, name_row):
        row = count_box.y + count_box.height / 2
        return -count_box.height <= row - name_row <= count_box.height * NEST_ROW_SPAN

    def uncounted(rows, counts):
        return [w for w in rows if not any(beside(c, w) for c in counts)]

    def row_name(self, count_box, rows):
        if rows is not None:
            named = getattr(self, "_ark_nest_named_rows", None) or []
        else:
            named = [((b.name or "").strip(), b.y + b.height / 2) for b in self.ocr(0.35, top, 1, 0.96)
                     if re.search(r"[\u4e00-\u9fff]", b.name or "") and not re.search(self.count_re, b.name or "")]
        return next((n for n, w in named if beside(count_box, w)), None)

    @override(NightmareNestTask, "find_nest", contract="NightmareNestTask.find_nest", adapt=True)
    @refuse(top_unread)
    def find_nest(self):
        rows = wanted_rows(self)
        if rows is not None and not rows:
            return None
        denominators = known_denominators(self)
        counts = self.ocr(0.35, top, 1, 0.96, match=self.count_re)
        if rows and uncounted(rows, counts):
            self.sleep(1)
            counts = self.ocr(0.35, top, 1, 0.96, match=self.count_re)
        # 分母不在已知列表（OCR 偶发读错，或者游戏版本加了新的分母）：隔 1 秒重读 1 次，两次读到同一个分母就当真分母用；
        # 两次不一样的，只跳过那一个点位，别的点位照刷（用户 11-30 08:27：第一优先是正常运行）。
        def odd_of(boxes):
            return {m.group(2) for b in boxes for m in re.finditer(self.count_re, b.name or "")
                    if m.group(2) not in denominators}
        odd_first = odd_of(counts)
        if odd_first:
            self.sleep(1)
            again = self.ocr(0.35, top, 1, 0.96, match=self.count_re)
            confirmed = odd_first & odd_of(again)
            if confirmed:
                self.log_info(f"nightmare nest: 计数的分母 {sorted(confirmed)} 不在已知列表，重读两次一样，当成真分母用")
                denominators = [*denominators, *sorted(confirmed)]
                counts = again
        hit_wanted = False
        seen_full = False
        seen_blacklisted = False
        odd_denoms = []
        for count_box in counts:
            for match in re.finditer(self.count_re, count_box.name):
                numerator, denominator = match.group(1), match.group(2)
                if rows is not None:
                    if not any(beside(count_box, w) for w in rows):
                        continue
                    hit_wanted = True
                if denominator not in denominators:
                    odd_denoms.append(count_box.name)
                    continue
                if numerator == denominator:
                    seen_full = True
                    continue
                cache_key = self._make_nest_cache_key(count_box, denominator)
                if cache_key in self._unreachable_nests:
                    seen_blacklisted = True
                    self.log_info(f"skip cached unreachable nightmare nest: {cache_key}")
                    continue
                self.log_info(f"{count_box} is not complete")
                if not hasattr(self, "_ark_nest_progress"):
                    self._ark_nest_progress = {}
                self._ark_nest_progress[cache_key] = numerator
                if not hasattr(self, "_ark_nest_names"):
                    self._ark_nest_names = {}
                self._ark_nest_names[cache_key] = row_name(self, count_box, rows)
                count_box.x = self.width_of_screen(0.9)
                count_box.y -= count_box.height * 0.9
                count_box.height = 1
                count_box.width = 1
                return NestTarget(count_box, cache_key)
        if rows and (unread := uncounted(rows, counts)):
            _shot(self, "nest_count_unread")
            self.log_error(f"nightmare nest: {NEST_COUNT_UNREAD}（名字所在行 {[round(w) for w in unread]}），"
                           f"这一屏不刷——**不是打满**。识字原文 {getattr(self, '_ark_nest_raw', None)}，"
                           "截图 nest_count_unread", notify=True)
            return None
        if rows is not None and hit_wanted:
            if odd_denoms:
                shown_denoms = "/".join(denominators)
                self.log_info(f"nightmare nest: 计数的分母不在已知列表（{shown_denoms}），重读两次也不一样，"
                              f"多半是 OCR 读错：{odd_denoms}。这几个点位这一轮跳过，"
                              "**这不是打满**")
            elif seen_blacklisted and not seen_full:
                self.log_info("nightmare nest: 指定点位本轮已拉黑（打完一局计数没涨），"
                              "跳过——**不是打满**")
            elif seen_full:
                _shot(self, "nest_all_full")
                self.log_info("nightmare nest: 指定点位都已打满，跳过（截图 nest_all_full）")
            else:
                self.log_info("nightmare nest: 指定点位没有可用的计数，跳过")
        return None

    # 若上游调整了 find_nest 识字区上沿且已自动读出生效，记入 _adapted 便于启动汇报与日志核对。
    if "NightmareNestTask.find_nest" in _applied and top is not None and abs(top - _NEST_TOP_BASELINE) > 1e-6:
        _adapted.append({
            "what": "NightmareNestTask.find_nest",
            "why": f"上游点位列表识字区上沿调整为 {top}（基线 {_NEST_TOP_BASELINE}），已自动按新版适配",
        })

    next_nest = NightmareNestTask.get_nest_to_go

    @override(NightmareNestTask, "get_nest_to_go")
    def get_nest_to_go(self):
        # 传送失败可能留下打开的大地图，重新开 F2 前先补一次 back 退回大世界。
        if getattr(self, "_ark_close_map", False):
            self._ark_close_map = False
            if not self.in_team_and_world():
                self.back(after_sleep=1)
                if not self.wait_until(self.in_team_and_world, time_out=5, raise_if_not_found=False):
                    _shot(self, "nest_map_still_open")
                    self.log_info("nightmare nest: 传送不过去之后关了一次地图，还是没回到大世界"
                                  f"（截图 nest_map_still_open）。整屏读到 {_screen_text(self)[:300]}")
        # 同一计数进度反复重选说明上一局毫无进展，拉黑跳过防死循环。
        while (nest := next_nest(self)) is not None:
            key = getattr(nest, "cache_key", None)
            if key is None:
                return nest
            progress = getattr(self, "_ark_nest_progress", {}).get(key, "")
            stamp = f"{key}@{progress}"
            tried = getattr(self, "_ark_nest_tried", None)
            if tried is None:
                tried = self._ark_nest_tried = set()
            if stamp in tried:
                self._unreachable_nests.add(key)
                self.log_info("nightmare nest: no progress after an attempt, "
                              f"skip: {key} (still {progress})")
                continue
            tried.add(stamp)
            return nest
        return None

    go = getattr(NightmareNestTask, "combat_nest", None)

    @override(NightmareNestTask, "combat_nest")
    def combat_nest(self, nest):
        _shot(self, "nest_go")
        key = getattr(nest, "cache_key", "")
        self.log_info(f"nightmare nest: 点进点位 {key}（截图 nest_go）")
        name = (getattr(self, "_ark_nest_names", None) or {}).get(key) or "?"
        self.log_info(f"{NEST_NAME_LINE}{name}")
        return go(self, nest)

    travel = getattr(NightmareNestTask, "_travel_to_nest_or_skip", None)

    @override(NightmareNestTask, "_travel_to_nest_or_skip")
    def _travel_to_nest_or_skip(self, nest):
        _shot(self, "nest_travel")
        went = travel(self, nest)
        if not went:
            self._ark_close_map = True
            _shot(self, "nest_unreachable")
            key = getattr(nest, "cache_key", "")
            self.log_info(f"nightmare nest: 传送不过去 {key}（截图 nest_travel / nest_unreachable）")
            # 同一聚落每趟首次传送失败自动解除上游拉黑再补试一次，第二次仍失败再放弃。
            retried = getattr(self, "_ark_travel_retried", None)
            if retried is None:
                retried = self._ark_travel_retried = set()
            if key and key not in retried:
                retried.add(key)
                self._unreachable_nests.discard(key)
                progress = getattr(self, "_ark_nest_progress", {}).get(key, "")
                (getattr(self, "_ark_nest_tried", None) or set()).discard(f"{key}@{progress}")
                self.log_info(f"nightmare nest: 传送不过去，马上再试一次 {key}")
            else:
                name = (getattr(self, "_ark_nest_names", None) or {}).get(key) or "?"
                self.log_info(f"{NEST_GAVE_UP_LINE}{key}（{name}）")
        return went

    def nest_entry(self, upstream):
        """run() 与 run_capture_mode() 共用的每趟状态重置、安全闸门与缺位告警。"""
        self._ark_nest_tried = set()
        self._ark_nest_progress = {}
        self._ark_travel_retried = set()
        self._ark_only_logged = None
        self._ark_close_map = False
        self._ark_nest_names = {}
        self._ark_nest_named_rows = []
        self._ark_nest_seen = False
        self._ark_nest_missed = None
        self._ark_nest_raw = None
        unreachable = getattr(self, "_unreachable_nests", None)
        if unreachable is not None:
            unreachable.clear()
        if "NightmareNestTask.find_nest" not in _applied and only_names(self):
            # 过滤钩子没装上时宁可这一轮不刷，绝不放任上游去刷全部未指定的聚落。
            self.log_info("nightmare nest: 只刷指定点位的改动没装上，这一轮不刷巢穴")
            return None
        if any(a.get("what") == "NightmareNestTask.find_nest" for a in _adapted) and only_names(self):
            self.log_info(f"nightmare nest: {NEST_ADAPTED}，这一轮请核对只进了指定点位")
        try:
            return upstream()
        finally:
            if self._ark_nest_missed is not None and not self._ark_nest_seen:
                self.log_error("nightmare nest: 列表里没找到指定的点位 "
                               f"{only_names(self)}；实际读到的是 {self._ark_nest_missed}", notify=True)

    nest_run = NightmareNestTask.run
    capture_run = getattr(NightmareNestTask, "run_capture_mode", None)

    @override(NightmareNestTask, "run")
    def run(self):
        return nest_entry(self, lambda: nest_run(self))

    @override(NightmareNestTask, "run_capture_mode")
    def run_capture_mode(self):
        return nest_entry(self, lambda: capture_run(self))


# === [okww_files/parts/entry.py.txt] ===
# -- 命令行 `-t N -e` 待启动登记（防止 ok-script 把命令行带起的日常误判取消） ------
PARAM_START = "命令行带起的任务登记成待启动"


def param_task_pending(controller, task, onetime_tasks):
    """把命令行下标对应的任务对象登记进 controller._pending，避免启动期间被误当取消。"""
    if isinstance(task, bool) or not isinstance(task, int):
        return None
    state = getattr(controller, "_pending", None)
    if not (isinstance(state, tuple) and len(state) == 2):
        return None
    lock, tasks = state
    obj = onetime_tasks[task]
    with lock:
        if obj not in tasks:
            tasks.append(obj)
    return obj


def _install_param_start():
    from ok import Logger, og
    from ok.core.start_controller import StartController

    log = Logger.get_logger("ark_overrides")
    if not isinstance(inspect.getattr_static(StartController, "_pending", None), property):
        return          # 旧版没有 _pending 列表，不会误吞命令行任务
    label = "StartController._do_start"
    upstream = getattr(StartController, "_do_start", None)
    if upstream is None:
        _skipped.append({"what": f"{label}（{PARAM_START}）", "why": "上游没有这个方法了（改名或删了）"})
        return

    def _do_start(self, task=None, exit_after=False):
        obj = None
        try:
            obj = param_task_pending(self, task, og.executor.onetime_tasks)
            if obj is not None:
                log.info(f"ark: {PARAM_START} {obj}")
        except Exception as e:  # noqa: BLE001 - 非法下标交由上游原逻辑报错
            log.info(f"ark: {PARAM_START}没做成：{e!r}")
        try:
            return upstream(self, task, exit_after)
        finally:
            if obj is not None:
                try:
                    self._discard_pending(obj)
                except Exception:  # noqa: BLE001
                    pass

    if why := _sig_mismatch(upstream, _do_start):
        _skipped.append({"what": f"{label}（{PARAM_START}）", "why": why})
        return
    StartController._do_start = _do_start
    _applied.append(label)


# -- 热更新重启防误退：游戏提示「游戏即将重启」等待期间暂不因游戏窗口关闭而退出 OK-WW --
_HOTFIX_RESTART_RE = re.compile(
    r"Game update completed|will restart|游戏即将重启|遊戲即將重啟|游戏更新完成|遊戲更新完成",
    re.I,
)
_HOTFIX_GRACE_S = 180.0
_hotfix_restart_until = [0.0]


class _HotfixBasicOptionsView:
    """只读代理：热更新重启窗口期拦截 Exit App when Game Exits，绝不写回磁盘配置。"""

    def __init__(self, inner):
        self._inner = inner

    def get(self, key, default=None):
        if key == "Exit App when Game Exits":
            return False
        return self._inner.get(key, default)

    def __getitem__(self, key):
        if key == "Exit App when Game Exits":
            return False
        return self._inner[key]

    def __contains__(self, key):
        return key in self._inner

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _HotfixGlobalConfigProxy:
    """只读代理：拦截 Basic Options 读取并返回屏蔽退出开关的只读视图。"""

    def __init__(self, inner):
        self._inner = inner

    def get_config(self, key):
        got = self._inner.get_config(key)
        if key == "Basic Options" and got is not None and callable(getattr(got, "get", None)):
            return _HotfixBasicOptionsView(got)
        return got

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _install_hotfix_restart_guard():
    try:
        from ok.device.capture_methods.hwnd_window import HwndWindow
    except Exception:  # noqa: BLE001
        _skipped.append({
            "what": "HwndWindow.do_update_window_size",
            "why": "上游没有这个类了（文件缺失或导入失败）",
        })
    else:
        win_label = "HwndWindow.do_update_window_size"
        win_upstream = getattr(HwndWindow, "do_update_window_size", None)
        if win_upstream is None or not callable(win_upstream):
            _skipped.append({"what": win_label, "why": "上游没有这个方法了（改名或删了）"})
        else:
            def do_update_window_size(self):
                if time.monotonic() < _hotfix_restart_until[0]:
                    orig_gc = getattr(self, "global_config", None)
                    if orig_gc is not None:
                        self.global_config = _HotfixGlobalConfigProxy(orig_gc)
                        try:
                            return win_upstream(self)
                        finally:
                            self.global_config = orig_gc
                return win_upstream(self)

            if why := _sig_mismatch(win_upstream, do_update_window_size):
                _skipped.append({"what": win_label, "why": why})
            else:
                HwndWindow.do_update_window_size = do_update_window_size
                _applied.append(win_label)

    try:
        from src.task.BaseWWTask import BaseWWTask
    except Exception:  # noqa: BLE001
        _skipped.append({
            "what": "BaseWWTask.wait_login",
            "why": "上游没有这个类了（文件缺失或导入失败）",
        })
    else:
        login_label = "BaseWWTask.wait_login"
        login_upstream = getattr(BaseWWTask, "wait_login", None)
        if login_upstream is None or not callable(login_upstream):
            _skipped.append({"what": login_label, "why": "上游没有这个方法了（改名或删了）"})
        else:
            def wait_login(self):
                sentinel = object()
                inst_dict = getattr(self, "__dict__", None)
                old_log = inst_dict.get("log_info", sentinel) if isinstance(inst_dict, dict) else sentinel
                old_click = inst_dict.get("click", sentinel) if isinstance(inst_dict, dict) else sentinel
                orig_log = self.log_info
                orig_click = self.click
                armed = [False]

                def _arm(why):
                    first = not armed[0]
                    armed[0] = True
                    _hotfix_restart_until[0] = time.monotonic() + _HOTFIX_GRACE_S
                    if first:
                        try:
                            orig_log(f"ark: 检测到游戏热更新重启（{why}），重启等待期间暂不因游戏退出而关闭 OK-WW")
                        except Exception:  # noqa: BLE001
                            pass

                def guarded_log_info(message, *a, **kw):
                    if _HOTFIX_RESTART_RE.search(str(message or "")):
                        _arm("热更新提示")
                    return orig_log(message, *a, **kw)

                def guarded_click(*a, **kw):
                    after = kw.get("after_sleep", 0)
                    if isinstance(after, (int, float)) and not isinstance(after, bool) and after >= 30:
                        _arm(f"确认重启等待 {after} 秒")
                    return orig_click(*a, **kw)

                self.log_info = guarded_log_info
                self.click = guarded_click
                try:
                    return login_upstream(self)
                finally:
                    if isinstance(inst_dict, dict):
                        if old_log is sentinel:
                            inst_dict.pop("log_info", None)
                        else:
                            inst_dict["log_info"] = old_log
                        if old_click is sentinel:
                            inst_dict.pop("click", None)
                        else:
                            inst_dict["click"] = old_click
                    if armed[0]:
                        _hotfix_restart_until[0] = 0.0

            if why := _sig_mismatch(login_upstream, wait_login):
                _skipped.append({"what": login_label, "why": why})
            else:
                BaseWWTask.wait_login = wait_login
                _applied.append(login_label)


def _current_overlay_sha() -> str:
    """计算当前生效 ark_overrides.py 文件字节的 SHA-256 前 16 位，供中继校验报告新鲜度（#208）。"""
    src_file = globals().get("__file__")
    if src_file:
        try:
            p = pathlib.Path(src_file)
            if p.is_file():
                return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        except OSError:
            pass
    return str(globals().get("_OVERLAY_SHA_OVERRIDE") or "")


def _write_report(error=""):
    """原子写出覆盖层启动报告（含 overlay_sha 与 written_ts），同目录临时文件 fsync 后替换。"""
    if os.name != "nt":
        return          # Mac 单测 exec 本文件时不写 Windows 报告路径
    target = pathlib.Path(REPORT)
    # 兼容测试把 os 替换成 SimpleNamespace(name="nt")：缺文件操作时回退加载期捕获的真 os 模块。
    fdopen = getattr(os, "fdopen", _OS.fdopen)
    fsync = getattr(os, "fsync", _OS.fsync)
    replace = getattr(os, "replace", _OS.replace)
    payload = json.dumps(
        {
            "applied": _applied,
            "skipped": _skipped,
            "adapted": _adapted,
            "error": error,
            "overlay_sha": _current_overlay_sha(),
            "written_ts": round(time.time(), 3),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    tmp = None
    try:
        fd, name = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
        tmp = pathlib.Path(name)
        with fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            fsync(fh.fileno())
        for attempt in range(6):
            try:
                replace(tmp, target)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.01)
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


# The launch-argument hook (-krqlv=hd) 已由 OK-WW 原生内置，此处仅按顺序执行覆盖装配。
try:
    _install_param_start()
except Exception:  # noqa: BLE001 - 绝不阻断 OK-WW 正常启动
    _skipped.append({
        "what": f"StartController._do_start（{PARAM_START}）",
        "why": "安装命令行待启动挂钩时发生异常",
        "detail": traceback.format_exc()[-300:],
    })
try:
    _install_hotfix_restart_guard()
except Exception:  # noqa: BLE001 - 绝不阻断 OK-WW 正常启动
    _skipped.append({
        "what": "BaseWWTask.wait_login",
        "why": "安装热更新重启防误退挂钩时发生异常",
        "detail": traceback.format_exc()[-300:],
    })
try:
    _install_hooks()
    _install_teleport()
    _install_nest()
    _install_claim()
    _install_battle_pass()
except Exception:  # noqa: BLE001 - 绝不阻断 OK-WW 正常启动
    _write_report(traceback.format_exc()[-800:])
else:
    _write_report()
