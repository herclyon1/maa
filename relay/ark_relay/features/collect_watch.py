"""实时监听 MaaEnd 双目录框架日志（debug/ 与 debug/cpp-algo/debug/）：
记录未走通的采集路线、驱动任务结束截图、向终末地看门狗提供真实进度与阻塞弹窗计数。

所有日志行解析均收口至唯一结构化层 `ark_relay.core.maafw_parser`：
- 协议更新 / 登录认证已失效弹窗检测走 `maafw_parser.ocr_hit_contains`，物理免疫 `[param_.expected=...]` 投毒；
- 任务/路线事件走 `maafw_parser.parse_event_line`，同时兼容双目录独立轮转与 `.log.gz` 压缩文件。
"""
from __future__ import annotations

import gzip
import logging
import re
import threading
import zlib
from pathlib import Path

from ark_relay.core import config, maafw_parser

log = logging.getLogger("ark.collect_watch")

# 阻塞终末地的弹窗文案常量（仅通过 maafw_parser 真实 OCR 命中计数，绝不从 param_.expected 误触发）
from ark_relay.features.collector_maaend import AGREEMENT_TEXT, LOGGED_OUT_TEXT  # noqa: E402 - 日志器之后导入

ENTRY = "AutoCollectSchedule"
_ROUTE_ACTION_NAME = re.compile(r"(?:__)?AutoCollect((?:Common)?Route\d+|[A-Za-z]+?\d+)Failed")
_ROUTE_PIPE_NAME = re.compile(r"AutoCollect([A-Za-z]+?\d+)[A-Z][A-Za-z]*")
_TASK = re.compile(r"\[msg=Tasker\.Task\.(Starting|Completed|Failed)\].*?\"entry\":\"" + ENTRY + r"\"")
_ROUTE_FAILED = re.compile(
    r"\[msg=Node\.Action\.Starting\].*?\"name\":\"(?:__)?AutoCollect((?:Common)?Route\d+|[A-Za-z]+?\d+)Failed\""
    r"|\[msg=Node\.PipelineNode\.Failed\].*?\"name\":\"AutoCollect([A-Za-z]+?\d+)[A-Z][A-Za-z]*\"")
_STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
# 只认 EventDispatcher::notify 本尊，过滤代理进程的同事件回显
_NOTIFY = "EventDispatcher::notify"
_PREFILTER = "AutoCollect"
_TASK_EVENT = "Tasker.Task."
COALESCE_SECONDS = 2.0
TICK_SECONDS = 60.0     # 无日志写入时的最长休眠周期，也是看门狗的心跳周期


class Watcher:
    """消费双目录 maafw.log 增量文本：追踪采集失败路线、弹窗命中与推进时间戳。测试可直接调用 `feed()`。"""

    def __init__(self, cfg, notifier, shots=None):
        self.cfg, self.notifier = cfg, notifier
        self.shots = shots               # task_shots.Shooter：每个任务结束时拍一张桌面截图
        self.failed: list[str] = []      # 本趟没走通的路线代号，例如 Route10
        # 主目录 <maaend>/debug/maafw.log 的游标状态（保持原属性名兼容既有测试）
        self._offset = 0
        self._tail = ""
        self._last_mtime = 0.0
        self._read_baks: set[str] = set()
        # 子代理目录 <maaend>/debug/cpp-algo/debug/maafw.log 的独立游标状态
        self._cpp_offset = 0
        self._cpp_tail = ""
        self._cpp_last_mtime = 0.0
        self._cpp_read_baks: set[str] = set()
        # 供 MaaEnd 看门狗读取：累计读到的完整行数（双目录轮转均计入）与最新时间戳
        self.lines_seen = 0
        self.last_stamp = ""
        # 供看门狗做 #187 阻塞弹窗判定：自中继启动以来真实 OCR 命中次数（物理免疫 param_.expected）
        self.agreement_seen = 0
        self.logout_seen = 0
        self._shots_broken = False       # 本趟任务截图排队异常仅告警一次
        self._read_err_warned: set[str] = set()  # 读日志异常按路径去重告警，恢复后清除

    # ---------------------------------------------------------------- parsing

    def feed(self, text: str) -> list[str]:
        """消费增量日志文本（任意行数），返回本批记录下来的说明。"""
        notes: list[str] = []
        lines = text.splitlines()
        # 严格经 maafw_parser 真实 OCR 命中检测（物理丢弃 [param_.expected=...] 配置区）
        if any(maafw_parser.ocr_hit_contains(ln, (AGREEMENT_TEXT,)) for ln in lines):
            self.agreement_seen += 1
        if any(maafw_parser.ocr_hit_contains(ln, (LOGGED_OUT_TEXT,)) for ln in lines):
            self.logout_seen += 1
        for line in lines:
            if _NOTIFY not in line:
                continue
            if self.shots is not None and _TASK_EVENT in line:
                try:
                    self.shots.on_line(line)    # 只入队，不阻塞等截图完成
                except Exception:  # 截图出错不打断日志监听；本趟只报一次
                    if not self._shots_broken:
                        self._shots_broken = True
                        log.warning("任务截图排队出错，这一趟后面的任务截图可能都没有", exc_info=True)
            if _PREFILTER not in line:
                continue
            ev = maafw_parser.parse_event_line(line)
            if ev is not None:
                name = str(ev.details.get("name") or "")
                rid = ""
                if ev.msg == "Node.Action.Starting" and (m := _ROUTE_ACTION_NAME.fullmatch(name)):
                    rid = m.group(1)
                elif ev.msg == "Node.PipelineNode.Failed" and (m := _ROUTE_PIPE_NAME.fullmatch(name)):
                    rid = m.group(1)
                if rid:
                    if rid not in self.failed:
                        self.failed.append(rid)
                elif (
                    ev.msg in ("Tasker.Task.Starting", "Tasker.Task.Completed", "Tasker.Task.Failed")
                    and ev.details.get("entry") == ENTRY
                ):
                    notes.extend(self._task_event(ev.msg.rsplit(".", 1)[-1], line))
                continue
            # 兼容历史精简测试行（缺少完整 JSON details 时回退正则）
            if m := _ROUTE_FAILED.search(line):
                rid = m.group(1) or m.group(2)
                if rid not in self.failed:
                    self.failed.append(rid)
            elif m := _TASK.search(line):
                notes.extend(self._task_event(m.group(1), line))
        return notes

    def _task_event(self, kind: str, line: str) -> list[str]:
        if kind == "Starting":
            self.failed = []
        elif kind == "Failed":
            when = (_STAMP.match(line) or [None, "?"])[1]
            log.info("自动采集这一趟失败（%s），没走通：%s", when,
                     "、".join(self.failed) if self.failed else "日志里没有点名哪条路线")
        return []

    # ---------------------------------------------------------------- the files

    def log_path(self) -> Path | None:
        """主框架日志 `<maaend>/debug/maafw.log`。"""
        return Path(self.cfg.maaend_dir) / "debug" / "maafw.log" if self.cfg.maaend_dir else None

    def cpp_log_path(self) -> Path | None:
        """子代理框架日志 `<maaend>/debug/cpp-algo/debug/maafw.log`。"""
        return Path(self.cfg.maaend_dir) / "debug" / "cpp-algo" / "debug" / "maafw.log" if self.cfg.maaend_dir else None

    def _arm_stream(self, p: Path | None, *, cpp: bool = False) -> None:
        """启动时把游标定位到现有文件末尾，避免把开机前旧日志的弹窗当成本趟事件。"""
        if p is None:
            return
        try:
            st = p.stat()
            baks = {
                q.name
                for q in [*p.parent.glob("maafw.bak.*.log"), *p.parent.glob("maafw.bak.*.log.gz")]
                if not q.name.endswith(".tmp")
            }
            if cpp:
                self._cpp_offset = st.st_size
                self._cpp_last_mtime = st.st_mtime
                self._cpp_read_baks = baks
            else:
                self._offset = st.st_size
                self._last_mtime = st.st_mtime
                self._read_baks = baks
            self._read_err_warned.discard(str(p))
        except FileNotFoundError:
            pass
        except OSError:
            key = str(p)
            if key not in self._read_err_warned:
                self._read_err_warned.add(key)
                log.debug("初始化定位 MaaEnd 日志末尾失败（%s）", p, exc_info=True)
                log.warning("初始化定位 MaaEnd 日志末尾失败", exc_info=True)

    def _poll_one(self, p: Path | None, *, cpp: bool = False) -> list[str]:
        """按单个日志流增量读取最新字节，并跟进该目录独立的 `.bak.*.log[.gz]` 轮转。"""
        if p is None:
            return []
        try:
            st = p.stat()
            size, mtime = st.st_size, st.st_mtime
        except FileNotFoundError:
            return []
        except OSError:
            key = str(p)
            if key not in self._read_err_warned:
                self._read_err_warned.add(key)
                log.debug("读取 MaaEnd 日志状态失败（%s）", p, exc_info=True)
                log.warning("读取 MaaEnd 日志状态失败，日志跟踪暂时失明", exc_info=True)
            return []
        offset = self._cpp_offset if cpp else self._offset
        last_mtime = self._cpp_last_mtime if cpp else self._last_mtime
        read_baks = self._cpp_read_baks if cpp else self._read_baks
        notes: list[str] = []
        if size < offset:
            # 发现文件变短（MaaFW 已把旧文件轮转成 maafw.bak.<stamp>.log[.gz]）：
            # 补读旧文件尾巴里还没读完的最后几行（含失败节点与弹窗 OCR），忽略未写完的 .tmp。
            baks = []
            for q in [*p.parent.glob("maafw.bak.*.log"), *p.parent.glob("maafw.bak.*.log.gz")]:
                if q.name.endswith(".tmp") or q.name in read_baks:
                    continue
                try:
                    qm = q.stat().st_mtime
                except OSError:
                    continue
                if last_mtime and qm < last_mtime - 2.0:
                    continue
                baks.append((qm, q))
            if baks:
                chosen = max(baks)[1]
                read_baks.add(chosen.name)
                notes.extend(self._read_from(chosen, offset, final=True, cpp=cpp))
            offset = 0
            if cpp:
                self._cpp_offset, self._cpp_tail = 0, ""
            else:
                self._offset, self._tail = 0, ""
        if cpp:
            self._cpp_last_mtime = mtime
        else:
            self._last_mtime = mtime
        notes.extend(self._read_from(p, offset, track=True, cpp=cpp))
        return notes

    def poll(self) -> list[str]:
        """同步拉取主目录 `debug/` 与子代理目录 `debug/cpp-algo/debug/` 的增量日志。"""
        notes = self._poll_one(self.log_path(), cpp=False)
        notes.extend(self._poll_one(self.cpp_log_path(), cpp=True))
        return notes

    def _read_from(
        self, p: Path, offset: int, *, track: bool = False, final: bool = False, cpp: bool = False
    ) -> list[str]:
        try:
            opener = gzip.open(p, "rb") if p.suffix == ".gz" else p.open("rb")
            with opener as fh:
                fh.seek(offset)
                data = fh.read()
        except FileNotFoundError:
            return []
        except (OSError, EOFError, zlib.error):
            key = str(p)
            if key not in self._read_err_warned:
                self._read_err_warned.add(key)
                log.debug("读取 MaaEnd 日志内容失败（%s）", p, exc_info=True)
                log.warning("读取 MaaEnd 日志内容失败，采集与看门狗已漏读本段日志", exc_info=True)
            return []
        self._read_err_warned.discard(str(p))
        if not data:
            return []
        prev_tail = self._cpp_tail if cpp else self._tail
        text = prev_tail + data.decode("utf-8", "replace")
        if final:
            text, rest = text.rstrip("\r\n"), ""
        else:
            text, _, rest = text.rpartition("\n")
        if text:
            self.lines_seen += text.count("\n") + 1
            for line in reversed(text.splitlines()):
                if m := _STAMP.match(line):
                    stamp = m.group(1)
                    # 双目录并行写入时只往前推进最新时间戳，不让旧目录时间戳倒退
                    if stamp > self.last_stamp:
                        self.last_stamp = stamp
                    break
        if track:
            if cpp:
                self._cpp_offset = offset + len(data)
                self._cpp_tail = rest
            else:
                self._offset = offset + len(data)
                self._tail = rest
        return self.feed(text)


_ACTIVE_LOCK = threading.Lock()
_ACTIVE: list[tuple[threading.Event, threading.Event, threading.Thread]] = []


def stop_all(timeout: float = 1.5) -> None:
    """优雅停止全部由 start() 启动的 MaaEnd 采集日志监听线程（供退出或单测回收）。"""
    with _ACTIVE_LOCK:
        items = list(_ACTIVE)
    for stop_ev, wake, _th in items:
        stop_ev.set()
        wake.set()
    for _stop_ev, _wake, th in items:
        if th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=timeout)


def start(cfg, notifier) -> bool:
    """启动双目录 MaaEnd 日志监听与看门狗线程；未配置目录或目录不存在时返回 False。"""
    from ark_relay.features import task_shots  # noqa: PLC0415
    from ark_relay.core import watch  # noqa: PLC0415
    try:
        task_shots.prune(cfg.state_dir)
    except Exception:
        log.warning("清旧的任务截图出错", exc_info=True)
    if not cfg.maaend_dir:
        log.info("没配 MaaEnd 目录，不盯采集日志")
        return False
    debug = Path(cfg.maaend_dir) / "debug"
    if not debug.is_dir():
        log.info("MaaEnd 的 debug 目录不存在（%s），不盯采集日志", debug)
        return False
    shots = None
    try:
        shots = task_shots.start(cfg)
    except Exception:
        log.warning("任务截图线程起不来，不截图", exc_info=True)
    w = Watcher(cfg, notifier, shots)
    w._arm_stream(w.log_path(), cpp=False)
    w._arm_stream(w.cpp_log_path(), cpp=True)
    from ark_relay.features import maaend_watchdog  # noqa: PLC0415
    dog = maaend_watchdog.Watchdog(notifier, debug, state_dir=cfg.state_dir)
    wake = threading.Event()
    if not watch.start(debug, wake):
        log.warning("挂不上 MaaEnd debug 目录的变更通知，MaaEnd 卡死看门狗和任务截图不工作")
        return False
    # Windows 下 watch.start(debug) 已自带子树监听（含 cpp-algo/debug/）；
    # 非 Windows 平台若子代理日志目录已存在，顺带挂上目录通知，确保双目录变更实时唤醒。
    cpp_debug = debug / "cpp-algo" / "debug"
    if not config.IS_WINDOWS and cpp_debug.is_dir():
        watch.start(cpp_debug, wake)

    stop_ev = threading.Event()
    item_ref: list = []

    def run() -> None:
        try:
            while not stop_ev.is_set():
                if wake.wait(timeout=TICK_SECONDS):
                    wake.clear()
                    if stop_ev.is_set():
                        break
                    if stop_ev.wait(timeout=COALESCE_SECONDS):     # MaaFW 每秒写数千行，合并 2 秒再批量读
                        break
                if stop_ev.is_set():
                    break
                try:
                    w.poll()
                except Exception:
                    log.exception("盯采集日志出错，继续")
                # 独立异常保护：看门狗异常绝不能停掉日志读取
                try:
                    dog.tick(w.lines_seen, w.last_stamp, w.agreement_seen, w.logout_seen)
                except Exception:
                    log.exception("MaaEnd 卡死看门狗出错，继续")
        finally:
            with _ACTIVE_LOCK:
                for entry in item_ref:
                    if entry in _ACTIVE:
                        _ACTIVE.remove(entry)

    th = threading.Thread(target=run, name="collect-watch", daemon=True)
    entry = (stop_ev, wake, th)
    item_ref.append(entry)
    with _ACTIVE_LOCK:
        _ACTIVE.append(entry)
    th.start()
    log.info("已挂上 MaaEnd 双目录日志监听：记下没走通的采集路线；MaaEnd 卡死就结束它%s",
             "；每个任务结束截一张桌面" if shots is not None else "")
    return True
