"""把中继的 OK-WW 覆盖层装到 `ok_tasks/ark_overrides.py`，并核对安装与生效状态。

ok-script 在启动时会执行工作目录下 `ok_tasks/` 里的 `.py` 文件。我们不改任何 OK-WW 上游源文件，
而是在仓库 `okww_files/parts/` 内按业务拆分维护，安装期确定性组装为**单一原子文件**
`ok_tasks/ark_overrides.py` 落盘（目标目录严格 1 个文件、零 `BaseTask` 子类、`-t 1 -e` 下标零偏移，
同字节跳过不触碰 `mtime` 防热重载重复套壳）。

上游兼容性校验已彻底拔除 6 处全文源码 SHA 死盯，改为结构契约＋参数签名探针；报告新鲜度只认
`overlay_sha`（已安装文件字节 SHA-256 前 16 位），根治同秒重装误读旧报告（#208）。
"""
from __future__ import annotations

import ast
import hashlib
import inspect
import logging
import re
from pathlib import Path

from ark_relay.core import config as _config, texts
from ark_relay.core.config import atomic_write_text, master_config_dir, programdata_path, read_json_loud

log = logging.getLogger("ark.okww_overlay")

# 全部 30 处覆盖挂载点与命令行待启动挂钩的封闭纯中文展示名（面向企微群与启动通知，绝不透出英文类名/方法名）。
_TARGET_CN: dict[str, str] = {
    "overlay-contracts": "覆盖层契约表",
    "src": "上游源码目录",
    "StartController._do_start": "命令行带起任务防取消",
    "HwndWindow.do_update_window_size": "热更新重启防误退",
    "BaseWWTask.wait_login": "热更新重启等待登录",
    "DailyTask.claim_battle_pass": "战令领奖",
    "DailyTask.claim_daily": "每日活跃领奖",
    "DailyTask.get_total_daily_points": "每日活跃度读取",
    "DailyTask.open_daily": "每日活跃面板打开",
    "DailyTask.run": "每日任务主流程",
    "DailyTask.run_additional_tasks": "每日附加任务",
    "BaseWWTask.get_stamina": "体力数值读取",
    "BaseWWTask.click_on_book_target": "图鉴目标点击",
    "FarmEchoTask.click_team_challenge": "声骸刷图进挑战",
    "FarmEchoTask.click_solo_challenge": "周本单人挑战",
    "FarmEchoTask.click_configured_boss_level": "周本难度选择",
    "FarmEchoTask.combat_once": "周本战斗收尾",
    "FarmEchoTask.handle_claim_button": "周本领奖确认",
    "FarmEchoTask.incr_drop": "周本掉落计数",
    "FarmEchoTask.run": "周本与刷声骸主流程",
    "FarmEchoTask.teleport_to_configured_boss": "周本传送定位",
    "FarmEchoTask.teleport_to_configured_boss_and_prepare": "周本传送准备",
    "TacetTask.farm_tacet": "无音区刷图",
    "TacetTask.use_stamina": "无音区体力消耗",
    "ForgeryTask.farm_forgery": "凝素领域刷图",
    "SimulationTask.farm_simulation": "模拟领域刷图",
    "BaseWWTask.tr": "任务日志英文原文保留",
    "BaseWWTask.walk_to_treasure": "打完副本走去宝箱",
    "BaseWWTask.find_f_with_text": "找交互键对齐领取",
    "BaseWWTask.pick_f": "按交互键防越箱重试",
    "NightmareNestTask.find_nest": "梦魇巢穴定位",
    "NightmareNestTask.get_nest_to_go": "梦魇巢穴目标选取",
    "NightmareNestTask.combat_nest": "梦魇巢穴战斗",
    "NightmareNestTask._travel_to_nest_or_skip": "梦魇巢穴传送跳过",
    "NightmareNestTask.run": "梦魇巢穴主流程",
    "NightmareNestTask.run_capture_mode": "梦魇巢穴捕获模式",
}


def _target_cn(raw: str) -> str:
    """把内部目标标识（如 FarmEchoTask.click_team_challenge 或 src/...）映射为封闭纯中文名。"""
    key = str(raw or "").strip()
    if key in _TARGET_CN:
        return _TARGET_CN[key]
    base = key.split("（", 1)[0].strip()
    if base in _TARGET_CN:
        return _TARGET_CN[base]
    if key.startswith("src/"):
        return "某份上游脚本文件"
    return "某处鸣潮衔接点"


def _reason_cn(why: str) -> str:
    """将跳过或违约说明收口为纯中文：本身过纯白话校验则保留，否则按特征折算为封闭中文短语。"""
    text = str(why or "").strip()
    if not text:
        return "上游写法和预期不一致"
    if not texts.plain(text):
        return text
    log.debug("覆盖层原始跳过原因含非白话内容，已折算为中文：%s", text)
    if "参数" in text:
        return "上游参数变了"
    if "支撑方法" in text:
        return "上游缺少必调支撑方法"
    if "上沿" in text:
        return "上游识字区上沿读不出"
    if "没有这个方法" in text:
        return "上游没有这个方法了"
    if "没有这个类" in text:
        return "上游没有这个类了"
    if "编码" in text:
        return "上游脚本文件编码读不出"
    if "语法" in text:
        return "上游脚本文件语法有错读不出"
    return "上游写法和预期不一致"


def _overlay_exc_cn(exc: BaseException) -> str:
    """把拼装/校验/写盘异常折算为封闭纯中文短语，原始异常仅记入 debug 日志。"""
    if isinstance(exc, FileNotFoundError):
        return "少了必需的组件文件"
    if isinstance(exc, UnicodeDecodeError):
        return "组件文件编码坏了"
    if isinstance(exc, SyntaxError):
        return "拼出来的改动文件有语法错"
    if isinstance(exc, PermissionError):
        return "目标文件被占用或没权限写"
    if isinstance(exc, IsADirectoryError):
        return "目标位置被文件夹占着"
    return "读写文件失败"

# ok-script 按工作目录查找 ok_tasks/，OK-WW 始终从该目录启动。
_WORKING = ("data", "apps", "ok-ww", "working")
TASKS_DIR = "ok_tasks"
FILE_NAME = "ark_overrides.py"
REPORT = Path(programdata_path("ark-okww-overlay.json"))
# 覆盖层读取母本 ConfigFile 目录的指路文件：ok-script 加载 configs/ 时会丢弃未知键，必须回读母本。
MASTER_POINTER = Path(programdata_path("ark-okww-master.txt"))

_FILES_DIR = Path(__file__).with_name("okww_files")
_PARTS_DIR = _FILES_DIR / "parts"
# 覆盖层源码只有 parts/ 这一份：装进 OK-WW 的、测试和门禁读的都是 source_text() 当场拼出来的文本。
# 确定性装配顺序：common 居首（保留模块文档字符串与全局导入），entry 居末（执行安装与写报告）。
# 子模块使用 .py.txt 模板后缀：被 make-manifest.py / packaging/build.py / selfupdate.py 完整打进游戏机包，
# 又不会被当成中继自己的模块导入或被逐文件的 .py 扫描器当成残缺代码。
PART_FILES = (
    "common.py.txt",
    "weekly_boss.py.txt",
    "boss_material.py.txt",
    "stamina_daily.py.txt",
    "echo_nest.py.txt",
    "entry.py.txt",
)

# 上游源码根目录（用于开跑前静态契约探针检查）。
_SRC = ("data", "apps", "ok-ww", "working", "src")
_NEST_TOP_RE = re.compile(r"self\.ocr\(\s*0\.35\s*,\s*(0?\.\d+)\s*,\s*1\s*,\s*0\.96")
_NEST_TOP_BASELINE = 0.25


def assemble_source() -> str:
    """将仓库 `okww_files/parts/` 下业务子模块按固定顺序确定性组装为单份 `ark_overrides.py` 文本。

    缺任何一片就抛 OSError（不退回别的副本），install() 照常把它报成装不上。"""
    chunks: list[str] = []
    for idx, name in enumerate(PART_FILES):
        raw = (_PARTS_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n").rstrip("\n")
        if idx == 0:
            chunks.append(raw)
        else:
            chunks.append(f"# === [okww_files/parts/{name}] ===\n{raw}")
    return "\n\n\n".join(chunks) + "\n"


def source_text() -> str:
    """返回本次要安装到目标 `ok_tasks/ark_overrides.py` 的完整源码文本。"""
    return assemble_source()


def file_sha(path: Path) -> str:
    """计算目标文件字节的 SHA-256 前 16 位；文件不可读时记录告警并返回空串。"""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except FileNotFoundError:
        return ""
    except OSError as exc:
        log.debug("计算 OK-WW 改动文件 %s 摘要失败：%s", path.name, exc)
        log.warning("计算鸣潮脚本改动文件校验值失败", exc_info=True)
        return ""


def target(okww_dir) -> "Path | None":
    if not okww_dir:
        return None
    return Path(okww_dir).joinpath(*_WORKING, TASKS_DIR, FILE_NAME)


class OverlayTrouble(Exception):
    """install() 或 write_master_pointer() 失败时抛出；str(exc) 为白话中文告警句。"""


def install(okww_dir) -> str:
    """将组装后的单文件覆盖层原子装入 `ok_tasks/ark_overrides.py`；字节无变化返回空串且不碰 mtime。

    安装后文件未就位或读回不一致时抛 OverlayTrouble。
    """
    dest = target(okww_dir)
    if dest is None:
        raise OverlayTrouble("找不到 OK-WW 目录，中继的改动文件没装上，OK-WW 会按原版跑")
    try:
        want = source_text()
    except (OSError, UnicodeDecodeError) as exc:
        cause = _overlay_exc_cn(exc)
        log.debug("拼装 OK-WW 改动文件失败：%s: %s", type(exc).__name__, exc)
        raise OverlayTrouble(f"**中继的改动文件拼不起来（{cause}）**，OK-WW 会按原版跑") from exc
    # 安装前先做完整语法编译校验：任一子模块写坏时当场拒装，绝不把编译不过的覆盖层写进 OK-WW。
    try:
        compile(want, str(dest), "exec")
    except SyntaxError as exc:
        log.debug("OK-WW 改动文件语法校验未通过（%s 第 %s 行）：%s", dest, exc.lineno, exc.msg)
        raise OverlayTrouble("**中继的改动文件语法校验没过**，已阻止安装，原版脚本不受影响") from exc
    data = want.encode("utf-8")          # atomic_write_text 原样写出这些 UTF-8 字节
    try:
        # 逐字节比对：内容完全一致时不写入、不触碰 mtime，避免 ok-script 监听 ok_tasks/ 热重载重复套壳。
        if dest.is_file() and dest.read_bytes() == data:
            _pending.clear()
            return ""
        running = okww_running()
        if running is True:
            # OK-WW 运行中暂缓替换；等中继下次自启任务或预更新关掉 OK-WW 后由 retry_pending 补装。
            _pending["dir"] = okww_dir
            return ("OK-WW 正在运行，中继的改动文件这次先不换（换了它会把新文件再执行一遍，改动套两层），"
                    "中继下次自己开跑或预更新前再装")
        if running is None and (_config.IS_WINDOWS or okww_running is not _DEFAULT_OKWW_RUNNING):
            # 进程表不可读时严格 fail-closed：绝不冒险热覆盖导致双层套壳，记 WARNING 并挂入待重试。
            _pending["dir"] = okww_dir
            log.warning("程序列表读不到，无法确认 OK-WW 是否正在运行，为防热覆盖双层套壳暂缓更换改动文件")
            return ("程序列表读不到，无法确认 OK-WW 是否正在运行，中继的改动文件这次先不换，"
                    "等程序列表恢复或下次发车/预更新前再装")
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(dest, want)
        if dest.read_bytes() != data:
            raise OverlayTrouble("**中继的改动文件写下去了，但读出来和写的不一样**，OK-WW 会按原版跑")
    except OSError as exc:
        cause = _overlay_exc_cn(exc)
        log.debug("安装 OK-WW 改动文件到 %s 失败：%s: %s", dest, type(exc).__name__, exc)
        raise OverlayTrouble(f"**中继的改动文件装不上（{cause}）**，OK-WW 会按原版跑") from exc
    _pending.clear()
    return f"中继给 OK-WW 的改动文件已装到 {dest}"


# 因 OK-WW 正在运行而暂缓安装的目录；空闲时为空。
_pending: dict = {}


def retry_pending(where: str) -> str:
    """在发车前或预更新关闭 OK-WW 后补装之前暂缓的覆盖层。"""
    if "dir" not in _pending:
        return ""
    try:
        line = install(_pending["dir"])
    except OverlayTrouble as exc:
        # 保留 _pending["dir"]，允许后续发车或预更新再次补装（不因瞬态占用永久放弃重试）
        log.warning("%s：%s", where, exc)
        return str(exc)
    if "dir" in _pending:
        line = (f"{where}：OK-WW 还开着，中继的改动文件还是旧的那份没换（中继重启时 OK-WW 正在跑），"
                "这一趟 OK-WW 按旧改动跑")
        log.warning("%s", line)
        return line
    if line:
        log.info("%s：%s", where, line)
    return line


def okww_running() -> "bool | None":
    """判断 OK-WW 进程是否在跑（python.exe/pythonw.exe 命令行含 OKWW_CMDLINE）；无法判断返 None。"""
    from ark_relay.core import config, desktop as procs  # noqa: PLC0415

    if not config.IS_WINDOWS:
        return None
    from ark_relay.core.config import OKWW_CMDLINE, PYTHON_HOSTS  # noqa: PLC0415
    rows = procs.python_processes(hosts=PYTHON_HOSTS, warn=False)
    if rows is None:
        log.warning("程序列表读不到，无法确认 OK-WW 是否正在运行")
        return None
    return any(OKWW_CMDLINE in cmd.lower() for _pid, cmd in rows)


_DEFAULT_OKWW_RUNNING = okww_running


def write_master_pointer(automas_dir) -> str:
    """写出 AUTO-MAS 下 OK-WW 母本 ConfigFile 的指路路径；已一致返回空串，失败抛 OverlayTrouble。"""
    d = master_config_dir(automas_dir, "DailyTask.json")
    if d is None:
        raise OverlayTrouble("找不到 OK-WW 的母本目录，「只刷指定残象聚落」这项设置 OK-WW 跑的时候读不到")
    try:
        if MASTER_POINTER.is_file() and MASTER_POINTER.read_text(encoding="utf-8").strip() == str(d):
            return ""
        atomic_write_text(MASTER_POINTER, str(d))
        if MASTER_POINTER.read_text(encoding="utf-8").strip() != str(d):
            raise OverlayTrouble("母本目录的指路文件写下去了，但读出来和写的不一样，「只刷指定残象聚落」这项设置 OK-WW 跑的时候读不到")
    except OSError as exc:
        cause = _overlay_exc_cn(exc)
        log.debug("写出母本指路文件 %s 失败：%s: %s", MASTER_POINTER, type(exc).__name__, exc)
        raise OverlayTrouble(f"母本目录的指路文件写不了（{cause}），「只刷指定残象聚落」这项设置 OK-WW 跑的时候读不到") from exc
    return ""


_CORRUPT_REPORT_ERR = "覆盖层启动报告损坏，读不出来"


def last_report() -> dict:
    """读取 OK-WW 上次启动写下的覆盖层报告；无报告返回 {}，文件损坏去重报 WARNING 并显式返回错误标记。"""
    data, corrupt = read_json_loud(REPORT, what="OK-WW 覆盖层启动报告", logger=log, expect_type=dict)
    if corrupt:
        return {"error": _CORRUPT_REPORT_ERR, "_report_corrupt": True}
    return data if isinstance(data, dict) else {}


def _report_is_stale(got: dict, okww_dir) -> bool:
    """校验磁盘报告是否已过期（#208）：报告里的 `overlay_sha` 必须等于当前已安装 `ark_overrides.py`
    的 SHA，不一致或报告里没有这一项（现行覆盖层每次都写它）都判过期；同一份代码写下的报告
    不因单纯 touch mtime 误判过期。"""
    if okww_dir is None:
        return False
    dest = target(okww_dir)
    if dest is None or not dest.is_file():
        log.warning("已安装的 OK-WW 改动文件不存在（%s），上次覆盖层启动报告视为过期", dest)
        return True
    try:
        cur_sha = hashlib.sha256(dest.read_bytes()).hexdigest()[:16]
    except OSError as exc:
        log.debug("读取已安装的 OK-WW 改动文件失败：%s", exc)
        log.warning("读取已安装的鸣潮脚本改动文件失败，上次启动报告视为过期", exc_info=True)
        return True
    return str(got.get("overlay_sha") or "").strip() != cur_sha


def report_snapshot() -> dict:
    """返回当前磁盘报告的快照（含 applied/skipped/adapted/error/written，及可选 overlay_sha/written_ts）。"""
    got = last_report()
    if not isinstance(got, dict) or not got:
        return {}
    try:
        mtime = REPORT.stat().st_mtime
    except OSError:
        return {}
    from datetime import datetime  # noqa: PLC0415
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    out = {k: got.get(k) for k in ("applied", "skipped", "adapted", "error")}
    if "overlay_sha" in got:
        out["overlay_sha"] = got.get("overlay_sha")
    if "written_ts" in got:
        out["written_ts"] = got.get("written_ts")
    out["written"] = datetime.fromtimestamp(mtime, tz=SERVER_TZ).isoformat(timespec="seconds")
    return out


def report_line(okww_dir=None) -> str:
    """有未贴上/报错/已适配项时返回纯中文说明，全部正常或报告已过期返回空串。"""
    got = last_report()
    if not got:
        return ""
    if got.get("_report_corrupt"):
        return str(got.get("error") or _CORRUPT_REPORT_ERR)
    if _report_is_stale(got, okww_dir):
        return ""
    if err := got.get("error"):
        return _error_line(got, str(err))
    skipped = got.get("skipped") or []
    adapted = got.get("adapted") or []
    parts = []
    if skipped:
        items = []
        for s in skipped:
            if not isinstance(s, dict):
                continue
            raw_what = str(s.get("what") or "")
            raw_why = str(s.get("why") or "")
            log.debug("OK-WW 覆盖层未贴上项：%s ｜ %s", raw_what, raw_why)
            items.append(f"{_target_cn(raw_what)}（{_reason_cn(raw_why)}）")
        if items:
            parts.append("OK-WW 有改动没贴上（上游契约和预期不一致）：" + "；".join(items))
    if adapted:
        ad_names = list(dict.fromkeys(
            _target_cn(str(a.get("what") or "")) for a in adapted if isinstance(a, dict)
        ))
        if ad_names:
            parts.append("OK-WW 升级改了这几处，中继已按新版适配：" + "、".join(ad_names))
    return "\n".join(parts)


# 扫描覆盖层源码里的全部挂载点（@override 与 _farm_hook）。
_SITE = re.compile(r'(?:@override|_farm_hook)\((\w+), "(\w+)"')


def _error_line(got: dict, err: str) -> str:
    """覆盖层执行到半路抛异常时，用纯中文点名已生效/未生效项，原始报错仅记 debug 日志。"""
    log.debug("OK-WW 覆盖层启动报错原文：%s", err)
    applied_raw = [str(a) for a in (got.get("applied") or [])]
    if not applied_raw:
        return "中继给 OK-WW 的改动文件自己报错了，改动一条都没生效，报错详情已记在中继日志里"
    done = applied_raw + [str(s.get("what", "")).split("（")[0] for s in (got.get("skipped") or [])
                          if isinstance(s, dict)]
    try:
        sites = [f"{c}.{m}" for c, m in _SITE.findall(source_text())]
    except (OSError, UnicodeDecodeError) as exc:
        log.debug("读取覆盖层源码汇总挂载点失败：%s", exc)
        log.warning("读取鸣潮改动源码汇总清单失败", exc_info=True)
        sites = []
    missing_raw = [t for t in dict.fromkeys(sites)
                   if not any(a == t or a.endswith("." + t) for a in done)]
    applied_cn = list(dict.fromkeys(_target_cn(a) for a in applied_raw))
    missing_cn = list(dict.fromkeys(_target_cn(t) for t in missing_raw))
    line = (f"中继给 OK-WW 的改动文件自己报错了，停在半路：已生效 {len(applied_raw)} 条（{'、'.join(applied_cn)}）"
            + (f"；没生效 {len(missing_raw)} 条（{'、'.join(missing_cn)}）" if missing_raw else "；之后的没装上"))
    return line + "，报错详情已记在中继日志里"


def nest_patch_present(okww_dir) -> bool | None:
    """根据上次有效报告判断残象聚落过滤钩子（find_nest）是否已绑上；无法判断返 None。"""
    if not okww_dir:
        return None
    got = last_report()
    if got and not _report_is_stale(got, okww_dir):
        bound = got.get("applied") or []
        if any(b.endswith(".find_nest") for b in bound):
            return True
        if got.get("error"):
            return False
        if any(s.get("what", "").endswith(".find_nest") for s in (got.get("skipped") or [])):
            return False
    return None


def _norm_sha(data: bytes) -> str:
    """统一折算 CRLF 为 LF 后的 SHA-256，消除 Windows 与 Mac 换行差异。"""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def nest_source_pristine(okww_dir) -> "tuple[bool, str]":
    """核对运行目录的 NightmareNestTask.py 是否与 OK-WW 自己的 git 副本完全一致。"""
    root = Path(okww_dir)
    work = root.joinpath(*_SRC, "task", "NightmareNestTask.py")
    repo = root.joinpath("data", "apps", "ok-ww", "repo", "src", "task", "NightmareNestTask.py")
    try:
        cur = work.read_bytes()
    except OSError as exc:
        return False, f"读不了运行的那份（{exc}）"
    sha = hashlib.sha1(cur).hexdigest()[:10]
    try:
        ref = repo.read_bytes()
    except OSError as exc:
        return False, f"OK-WW 自己的 git 副本读不了（{exc}），没法核对；运行的那份 sha1 {sha}"
    if _norm_sha(cur) != _norm_sha(ref):
        return False, (f"运行的那份（{len(cur)} 字节，sha1 {sha}）和 OK-WW 自己的 git 副本"
                       f"（{len(ref)} 字节，sha1 {hashlib.sha1(ref).hexdigest()[:10]}）不一样，有人改过")
    return True, f"{len(cur)} 字节，sha1 {sha}"


# -- 开跑前静态结构契约探针（彻底替代 6 处全文源码 SHA 校验） ------------------------

def contracts(text: str | None = None) -> dict:
    """从覆盖层源码解析 `_CONTRACTS` 结构契约表；解析不到或部件读不出返回 {}。"""
    if text is None:
        try:
            text = source_text()
        except (OSError, UnicodeDecodeError) as exc:
            log.debug("读取覆盖层源码解析契约表失败：%s", exc)
            log.warning("读取鸣潮改动源码核对清单失败", exc_info=True)
            return {}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as exc:
        log.debug("解析覆盖层契约表语法失败：%s", exc)
        log.warning("解析鸣潮改动源码核对清单语法失败", exc_info=True)
        return {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "_CONTRACTS"):
            try:
                got = ast.literal_eval(node.value)
            except ValueError:
                return {}
            return got if isinstance(got, dict) else {}
    return {}


def _classes(src_dir: Path, *, errors: "list[dict] | None" = None) -> dict:
    """扫描 `src_dir/**/*.py`，返回 `{类名: (源码行列表, {方法名: (起始行号, AST节点)}, 父类名列表)}`。

    传入 `errors` 列表时，把不可读、编码坏或语法有错的上游文件显式登记下来，绝不静默跳过；
    `why` 保持纯中文，具体相对路径放在结构化 `file` 字段与 debug 日志里。
    """
    out = {}
    for f in sorted(src_dir.rglob("*.py")):
        rel = f.relative_to(src_dir).as_posix()
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            log.debug("上游文件 src/%s 编码读不出：%s", rel, exc)
            if errors is not None:
                errors.append({
                    "file": rel,
                    "stem": f.stem,
                    "got": "decode-error",
                    "why": "上游脚本文件编码读不出",
                    "detail": f"src/{rel}",
                })
            continue
        except OSError as exc:
            log.debug("上游文件 src/%s 读不了：%s", rel, exc)
            if errors is not None:
                errors.append({
                    "file": rel,
                    "stem": f.stem,
                    "got": "read-error",
                    "why": "上游脚本文件读不了",
                    "detail": f"src/{rel}",
                })
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError) as exc:
            log.debug("上游文件 src/%s 语法有错：%s", rel, exc)
            if errors is not None:
                errors.append({
                    "file": rel,
                    "stem": f.stem,
                    "got": "syntax-error",
                    "why": "上游脚本文件语法有错读不出",
                    "detail": f"src/{rel}",
                })
            continue
        lines = text.splitlines(keepends=True)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            methods = {}
            for fn in node.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    start = min([d.lineno for d in fn.decorator_list] + [fn.lineno]) - 1
                    methods[fn.name] = (start, fn)
            bases = [b.id for b in node.bases if isinstance(b, ast.Name)]
            out.setdefault(node.name, (lines, methods, bases))
    return out


def _find_method(classes: dict, cls: str, name: str, seen=None) -> "tuple[str, ast.AST | None]":
    """沿类及已知父类查找方法源码与 AST 节点；找不到返回 ('', None)。"""
    seen = set() if seen is None else seen
    if cls in seen or cls not in classes:
        return "", None
    seen.add(cls)
    lines, methods, bases = classes[cls]
    if name in methods:
        start, node = methods[name]
        return "".join(inspect.getblock(lines[start:])), node
    for b in bases:
        text, node = _find_method(classes, b, name, seen)
        if node is not None:
            return text, node
    # 上游 CombatCheck 位于 src/combat/，若最小测试目录仅含 src/task/，沿 BaseWWTask 补查一次。
    if "BaseCombatTask" in bases and "BaseWWTask" in classes and "BaseWWTask" not in seen:
        return _find_method(classes, "BaseWWTask", name, seen)
    return "", None


_HAS_DEFAULT = object()


def _ast_func_to_signature(fn: "ast.FunctionDef | ast.AsyncFunctionDef") -> inspect.Signature:
    """将上游方法 AST 节点无损转为标准 inspect.Signature，交由统一兼容引擎校验。"""
    a = fn.args
    P = inspect.Parameter
    params: list[inspect.Parameter] = []
    pos_all = list(a.posonlyargs) + list(a.args)
    n_posonly = len(a.posonlyargs)
    first_default = len(pos_all) - len(a.defaults)
    for idx, arg in enumerate(pos_all):
        kind = P.POSITIONAL_ONLY if idx < n_posonly else P.POSITIONAL_OR_KEYWORD
        default = _HAS_DEFAULT if idx >= first_default else P.empty
        params.append(P(arg.arg, kind, default=default))
    if a.vararg is not None:
        params.append(P(a.vararg.arg, P.VAR_POSITIONAL))
    for arg, kw_def in zip(a.kwonlyargs, a.kw_defaults, strict=True):
        default = _HAS_DEFAULT if kw_def is not None else P.empty
        params.append(P(arg.arg, P.KEYWORD_ONLY, default=default))
    if a.kwarg is not None:
        params.append(P(a.kwarg.arg, P.VAR_KEYWORD))
    return inspect.Signature(params)


def _params_to_signature(expected_params: "tuple[str, ...]") -> inspect.Signature:
    """将契约参数元组（如 ('self',) 或 ('self', '*args', '**kw')）转为标准 inspect.Signature。"""
    P = inspect.Parameter
    params: list[inspect.Parameter] = []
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


def check_sig_compat(
    up_sig: inspect.Signature,
    ours_sig: inspect.Signature,
    *,
    reverse: bool = False,
) -> str:
    """统一签名兼容校验引擎（与 `parts/common.py.txt` 逐逻辑完全一致，覆盖全部 5 种参数形态）。

    判定 `ours_sig` 能否安全承接 `up_sig` 全部合法调用且不发生跨下标错位绑定：
    1. 位置参数上限；2. 关键字允许集；3. 位置与关键字冲突；4. 必填参数保底满足。
    兼容返回空串；不兼容返回纯中文原因。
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

    gaps: list[str] = []

    def add(msg: str) -> None:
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


def _contract_params_mismatch(up_sig: inspect.Signature, expected_params) -> str:
    """通过统一签名引擎按契约 `params` 双向核验上游签名。"""
    contract_sig = _params_to_signature(tuple(expected_params))
    if why := check_sig_compat(up_sig, contract_sig):
        return why
    return check_sig_compat(contract_sig, up_sig, reverse=True)


def _ast_sig_mismatch(fn_node, ours_or_params) -> str:
    """静态校验上游方法 AST 参数签名：经 `_ast_func_to_signature` 统一走 `check_sig_compat`。"""
    up_sig = _ast_func_to_signature(fn_node)
    if isinstance(ours_or_params, inspect.Signature):
        return check_sig_compat(up_sig, ours_or_params)
    if isinstance(ours_or_params, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return check_sig_compat(up_sig, _ast_func_to_signature(ours_or_params))
    return _contract_params_mismatch(up_sig, ours_or_params)


def _extract_nest_top(method_src: str) -> "float | None":
    m = _NEST_TOP_RE.search(method_src or "")
    if not m:
        return None
    try:
        top = float(m.group(1))
    except ValueError:
        return None
    return top if 0.0 < top < 0.6 else None


def _check_one_contract(
    classes: dict,
    label: str,
    spec: dict,
    err_by_stem: "dict[str, dict] | None" = None,
    used_errors: "set[str] | None" = None,
) -> "dict | None":
    """对单条契约做静态结构探针校验；通过返回 None，违约或坐标变化返回结构化字典（why 保证纯中文）。"""
    cls, name = label.split(".", 1)
    if cls not in classes:
        if err_by_stem and cls in err_by_stem:
            err = err_by_stem[cls]
            if used_errors is not None:
                used_errors.add(err["file"])
            return {
                "what": label,
                "why": err["why"],
                "got": err["got"],
                "adapt": False,
                "detail": err.get("detail", ""),
            }
        return {"what": label, "why": "上游没有这个类了（文件缺失或类已改名）", "got": "class-missing", "adapt": False}
    method_src, fn_node = _find_method(classes, cls, name)
    if fn_node is None:
        return {"what": label, "why": "上游没有这个方法了（改名或删了）", "got": "missing", "adapt": False}
    expected_params = tuple(spec.get("params", ("self",)))
    if why := _ast_sig_mismatch(fn_node, expected_params):
        return {
            "what": label,
            "why": why,
            "got": "sig",
            "adapt": False,
            "detail": f"up={_ast_func_to_signature(fn_node)} expect={expected_params}",
        }
    # 校验位于 OK-WW 自有 src/ 内的必调支撑方法。
    missing_hooks = []
    for req in spec.get("src_methods", ()):
        _, req_node = _find_method(classes, cls, req)
        if req_node is None:
            missing_hooks.append(req)
    if missing_hooks:
        return {
            "what": label,
            "why": f"上游缺少必调支撑方法（共 {len(missing_hooks)} 个）",
            "got": "missing-hook:" + ",".join(missing_hooks),
            "adapt": False,
            "detail": ",".join(missing_hooks),
        }
    if label == "NightmareNestTask.find_nest":
        top = _extract_nest_top(method_src)
        if top is None:
            return {"what": label, "why": "上游梦魇巢穴定位里读不到点位列表识字区的上沿",
                    "got": "top=unread", "adapt": False}
        if abs(top - _NEST_TOP_BASELINE) > 1e-6:
            return {"what": label, "why": f"上游识字区上沿调整为 {top}", "got": f"top={top}", "adapt": True}
    return None


def drift(okww_dir) -> list[dict]:
    """用结构契约＋签名探针静态扫描磁盘上的 OK-WW 源码；全部满足返回 []（加注释/空行/微调 0 误报），
    若契约表缺失或已知 OK-WW 目录下找不到源码/扫不到任何类则显式报错，绝不静默返回 []。"""
    if not okww_dir:
        return []
    spec_map = contracts()
    if not spec_map:
        return [{
            "what": "overlay-contracts",
            "why": "中继覆盖层契约表读不出来",
            "got": "contracts-empty",
            "adapt": False,
        }]
    root = Path(okww_dir)
    src = root.joinpath(*_SRC)
    if not src.is_dir():
        okww_app = root / "data" / "apps" / "ok-ww"
        has_okww_layout = root.is_dir() and (
            (root / "ok-ww.exe").exists()
            or (okww_app / "app.json").exists()
            or (okww_app / "repo").exists()
            or (okww_app / "python").exists()
        )
        if has_okww_layout:
            return [{
                "what": "src",
                "why": "找不到上游源码目录，契约核对无法确认",
                "got": "src-missing",
                "adapt": False,
            }]
        return []
    scan_errors: list[dict] = []
    classes = _classes(src, errors=scan_errors)
    if not classes and not scan_errors:
        return [{
            "what": "src",
            "why": "上游源码目录里没扫到任何类，契约核对无法确认",
            "got": "src-empty",
            "adapt": False,
        }]
    err_by_stem: dict[str, dict] = {}
    for err in scan_errors:
        err_by_stem.setdefault(err["stem"], err)
    used_error_files: set[str] = set()
    out = []
    for label, spec in spec_map.items():
        if hit := _check_one_contract(classes, label, spec, err_by_stem, used_error_files):
            out.append(hit)
    # 未对应到具体契约类名的坏文件（如改名或非契约文件名但读不出/语法错）同样显式报出。
    for err in scan_errors:
        if err["file"] not in used_error_files:
            out.append({
                "what": f"src/{err['file']}",
                "why": err["why"],
                "got": err["got"],
                "adapt": False,
                "detail": err.get("detail", ""),
            })
    return out


def drift_line(okww_dir, state_dir=None) -> str:
    """把静态契约探针发现的问题拼成一句纯中文；全部正常或纯适配项已报过时返回空串。"""
    found = drift(okww_dir)
    if not found:
        return ""
    adapted = [d for d in found if d.get("adapt")]
    skipped = [d for d in found if not d.get("adapt")]
    sig = ";".join(f"{d['what']}={d['got']}" for d in found)
    mark = Path(state_dir) / "okww-drift.txt" if state_dir else None
    try:
        if (not skipped and mark is not None and mark.is_file()
                and mark.read_text(encoding="utf-8") == sig):
            return ""
        if mark is not None:
            atomic_write_text(mark, sig)
    except OSError as exc:
        log.debug("读写 OK-WW 漂移去重标记 %s 失败：%s", mark, exc)
        log.warning("读写鸣潮脚本改动核对去重记录失败", exc_info=True)
    for d in found:
        log.debug("OK-WW 静态探针命中：what=%s got=%s adapt=%s detail=%s",
                  d.get("what"), d.get("got"), d.get("adapt"), d.get("detail", ""))
    adapt_names = list(dict.fromkeys(_target_cn(d["what"]) for d in adapted))
    adapt_part = (
        f"OK-WW 升级改了{'、'.join(adapt_names)}，中继会按新版适配后换上，适配不了就不换，并另外报出来"
        if adapt_names else ""
    )
    if not skipped:
        return adapt_part
    skipped_names = "、".join(f"{_target_cn(d['what'])}（{_reason_cn(d['why'])}）" for d in skipped)
    line = (f"OK-WW 升级后，中继的改动有 {len(skipped)} 处和新版契约对不上："
            f"{skipped_names}，这一处先按 OK-WW 新版跑，等我们适配")
    return line + (f"；另外 {adapt_part}" if adapt_part else "")
