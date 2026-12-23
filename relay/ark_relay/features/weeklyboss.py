"""鸣潮周本（战歌重奏）周开关：本周 3 次领满后自动摘掉，周一 04:00 自动恢复。

写入对象为 AUTO-MAS 下 OK-WW 的母本配置目录（`DailyTask.json` 附加任务列表与 `FarmEchoTask.json`
周本目标/最高难度/次数）。周本上限 `WEEKLY_BOSSES` 与最高等级优先从本机 OK-WW 任务定义动态读取，
读不到再回退现役默认值（9 / 90），不因游戏新增周本或提高等级上限直接炸掉。
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core.config import SERVER_TZ, atomic_write_text, backup_file, okww_root, read_json_loud
from ark_relay.core.wuwa_tables import _to_pos_int, read_okww_boss_levels, read_okww_int
from ark_relay.features import outcome
from ark_relay.features.annihilation import DAILY, KEY, WeekGate, master_file, week_key

log = logging.getLogger("ark.weeklyboss")

TASK_NAME = "Teleport and Farm 4C Echo"     # 「传送并刷取4C声骸」
# 现役默认等级表与最高级兜底值；实际运行时优先从本机 OK-WW 的 FarmEchoTask.py 动态读取。
LEVELS = ("50", "60", "70", "80", "90")
MAX_LEVEL = LEVELS[-1]
COUNT = 3                                   # 游戏规则：每周 3 次奖励领取机会

FARM = "FarmEchoTask.json"
WEEKLY = "Weekly Challenge"                 # 「战歌重奏」
# 周本数量现役兜底值；运行期由 weekly_boss_count() 优先从本机 OK-WW FarmEchoTask.py 动态读取。
WEEKLY_BOSSES = 9
# 写给 OK-WW 覆盖层读的目标周本名/副本名（供按副本名定位并防版本增新周本导致下标漂移打错）。
TARGET_FILE = "weekly-boss-target.json"


_file = master_file


def _read(f: "Path | None") -> "dict | None":
    if f is None:
        return None
    data, _corrupt = read_json_loud(f, what="鸣潮周本设置文件", logger=log, expect_type=dict)
    return data if isinstance(data, dict) else None


def _write(f: Path, cfg: dict, *, state_dir: "Path | None" = None) -> bool:
    # 写母本前先走统一 backup_file 备份，再原地原子替换：绝不留下半截设置。
    if f.is_file():
        try:
            backup_file(f, tag="weeklyboss", state_dir=state_dir)
        except OSError as exc:
            log.debug("备份鸣潮周本母本 %s 失败（%s: %s）", f, type(exc).__name__, exc)
            log.warning("备份鸣潮周本设置失败，拒绝覆盖原文件", exc_info=True)
            return False
    try:
        atomic_write_text(f, json.dumps(cfg, ensure_ascii=False, indent=2))
    except OSError as exc:
        log.debug("写入鸣潮周本母本 %s 失败（%s: %s）", f, type(exc).__name__, exc)
        log.warning("鸣潮周本设置写不进去，先按原样保留", exc_info=True)
        return False
    return True


def weekly_boss_count(okww_dir=None, automas_dir=None) -> int:
    """获取当前周本数量上限：优先读本机 OK-WW `FarmEchoTask.py` 的 `total_weekly_number`，
    其次读母本 `FarmEchoTask.json` 的同名配置键，均读不到则回退默认值 `WEEKLY_BOSSES`。
    """
    detected = read_okww_int("FarmEchoTask.py", "total_weekly_number", 0,
                             okww_dir=okww_dir, automas_dir=automas_dir)
    if detected > 0:
        return detected
    if automas_dir:
        cfg = _read(_file(automas_dir, FARM))
        if isinstance(cfg, dict):
            val = cfg.get("total_weekly_number")
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
    return WEEKLY_BOSSES


def max_boss_level(okww_dir=None, automas_dir=None) -> str:
    """获取周本最高难度等级：优先读本机 OK-WW `FarmEchoTask.py` 等级选项最大值，读不到回退 MAX_LEVEL。"""
    opts = read_okww_boss_levels(okww_dir=okww_dir, automas_dir=automas_dir, default=LEVELS)
    return max(opts, key=int) if opts else MAX_LEVEL


_OKWW_LOG_NAME = re.compile(r"^[^/\\]+\.log(?:\.\d+)?$", re.I)


def _okww_log() -> "Path | None":
    """定位 OK-WW 最新日志（优先 `ARK_OKWW_LOG`，否则取 `ARK_OKWW_DIR` 下 logs/ 最新 `.log`/`.log.N` 文件）。"""
    if path := os.environ.get("ARK_OKWW_LOG"):
        return Path(path)
    root = okww_root()
    logs = Path(root) / "data" / "apps" / "ok-ww" / "working" / "logs"
    try:
        cands: list[tuple[float, Path]] = []
        for q in logs.iterdir():
            if not q.is_file() or not _OKWW_LOG_NAME.match(q.name):
                continue
            try:
                cands.append((q.stat().st_mtime, q))
            except OSError:
                continue
        if not cands:
            raise ValueError("empty")
        return max(cands, key=lambda x: x[0])[1]
    except (OSError, ValueError):
        log.warning("OK-WW 的日志目录 %s 里没有日志，周本记账这一轮跳过", logs)
        return None


def remaining_from_log() -> "int | None":
    """从 OK-WW 日志里读最新一次「本周剩余可收取次数」，读不到返回 None。"""
    text = _okww_log_text()
    return None if text is None else left_after_claims(text)


def _okww_log_text() -> "str | None":
    f = _okww_log()
    if f is None:
        return None
    try:
        return Path(str(f)).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.debug("读取 OK-WW 日志 %s 失败（%s: %s）", f, type(exc).__name__, exc)
        log.info("鸣潮脚本运行日志读不出来，周本记账这一轮跳过", exc_info=True)
        return None


def _since(text: str, since: "datetime | None") -> str:
    """只截取 `since` 时刻及之后的日志行（无时间戳续行跟随上一行）；since 为 None 时返回全文。"""
    if since is None:
        return text
    since = (since.astimezone(SERVER_TZ) if since.tzinfo else since.replace(tzinfo=SERVER_TZ)).replace(microsecond=0)
    keep, out = False, []
    for line in text.splitlines():
        try:
            t = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
        except ValueError:
            t = None
        if t is not None:
            keep = t >= since
        if keep:
            out.append(line)
    return "\n".join(out)


def left_after_claims(text: str) -> "int | None":
    """按游戏界面实际读数（进本前或领奖后回读）返回本周剩余领奖次数；绝不靠点确认猜测扣减。"""
    return outcome.weekly_left(text)


_NAME_RE = re.compile(r"周本名称原文:\s*\[(.*?)\]")


def name_from_log(text: "str | None" = None, since: "datetime | None" = None) -> str:
    """从 OK-WW 日志读取最新一次周本 OCR 名称；可传入已过滤文本避免重复读盘与串读旧名。"""
    raw = _okww_log_text() if text is None else text
    if raw is None:
        return ""
    if since is not None:
        raw = _since(raw, since)
    hits = _NAME_RE.findall(raw)
    if not hits:
        return ""
    first = hits[-1].split(",")[0].strip().strip("'\"")
    return re.sub(r"_[\d.]+$", "", first).strip()


def _sync_target_file(state_dir: "Path | None", s: dict) -> None:
    """把当前周本的副本名与 Boss 名同步给 OK-WW 覆盖层；无显式目标名时清掉旧文件免误拦。"""
    if state_dir is None:
        return
    p = Path(state_dir) / TARGET_FILE
    domain = str(s.get("domain") or "").strip()
    expected = str(s.get("expected_name") or "").strip()
    if not domain and not expected:
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            log.debug("清理旧周本目标文件 %s 失败", p, exc_info=True)
        return
    payload = {"index": _to_pos_int(s.get("index")) or 1, "name": expected, "domain": domain}
    raw = json.dumps(payload, ensure_ascii=False)
    try:
        if p.is_file() and p.read_text(encoding="utf-8") == raw:
            return
        atomic_write_text(p, raw)
    except OSError:
        log.warning("写入周本目标核对文件 %s 失败", p, exc_info=True)


def _plan_summary(plan: dict) -> str:
    """把多周轮换计划压缩成一行可读进度，供手机端和日志展示。"""
    if not isinstance(plan, dict):
        return ""
    steps = plan.get("steps") or []
    parts = []
    for st in steps:
        lbl = str(st.get("name") or f"第{st.get('index')}个")
        parts.append(f"{lbl}({int(st.get('done_weeks') or 0)}/{int(st.get('weeks') or 1)}周)")
    ret = plan.get("return_to") or {}
    if ret:
        ret_lbl = ret.get("name") or f"第{ret.get('index', 1)}个"
        parts.append(f"回{ret_lbl}")
    prefix = f"[{plan['start_week']}起] " if plan.get("start_week") else ""
    return prefix + " → ".join(parts)


def _sync_plan(s: dict, week: str) -> bool:
    """按当前游戏周把到期的轮换计划同步到 index/name/domain/expected_name；无变更返回 False。"""
    plan = s.get("plan")
    if not isinstance(plan, dict):
        return False
    start_week = str(plan.get("start_week") or "")
    if start_week and week < start_week:
        return False
    steps = plan.get("steps") or []
    cur = next((st for st in steps if int(st.get("done_weeks") or 0) < int(st.get("weeks") or 1)), None)
    if cur is not None:
        want = {
            "index": _to_pos_int(cur.get("index")) or 1,
            "name": str(cur.get("name") or ""),
            "expected_name": str(cur.get("name") or ""),
            "domain": str(cur.get("domain") or ""),
        }
        changed = any(s.get(k) != v for k, v in want.items())
        if changed:
            s.update(want)
        return changed
    # 全部计划周数已跑满：切回原来的周本并移除计划。
    ret = plan.get("return_to") or {}
    s["index"] = _to_pos_int(ret.get("index")) or 1
    s["name"] = str(ret.get("name") or "")
    s["expected_name"] = str(ret.get("name") or "")
    s["domain"] = str(ret.get("domain") or "")
    s.pop("plan", None)
    return True


class WeeklyBossGate(WeekGate):
    """记录本周周本 3 次是否已领满的状态门：weekly.boss = {'done_week', 'name', 'index', 'plan'?}。"""

    NAME = "鸣潮 · 周本"
    STATE_KEY = "boss"
    REOPENED = "新的一周，周本记账已清（上周 %s）"
    _log = log

    def __init__(self, state_dir: Path, automas_dir=None):
        super().__init__(state_dir, automas_dir)
        self._last_error = ""

    @property
    def last_error(self) -> str:
        """最近一次 enforce() 的错误码（空串表示正常）。"""
        return self._last_error

    def current_index(self) -> "int | None":
        """返回状态库里当前登记的周本序号（未配置过时返回 None），供 commands.py 回滚使用。"""
        val = self._load().get("index")
        return _to_pos_int(val) if val is not None else None

    def restore_index(self, idx: "int | None") -> None:
        """将状态库里的周本序号恢复为 `idx`（None 表示清空 index 字段），供 commands.py 写母本失败时回滚。"""
        s = self._load()
        if idx is None:
            s.pop("index", None)
        else:
            s["index"] = idx
        self._save(s)

    def maybe_reopen(self, now: "datetime | None" = None) -> str:
        """新一周启动时清理上周完结记账，并在计划到周时自动切换本周目标周本。"""
        ref = now or datetime.now(tz=SERVER_TZ)
        state = self._load()
        done = state.get("done_week")
        week = week_key(ref)
        if not done or done == week:
            return ""
        state.pop("done_week", None)
        _sync_plan(state, week)
        self._save(state)
        _sync_target_file(self.state_dir, state)
        self._log.info(self.REOPENED, done)
        return self.week_line(ref)

    def settings(self, now: "datetime | None" = None) -> dict:
        """返回给手机页与日报读取的当前周本设置。"""
        ref = now or datetime.now(tz=SERVER_TZ)
        s = self._load()
        week = week_key(ref)
        if _sync_plan(s, week):
            self._save(s)
        out = {"名字": str(s.get("name") or ""),
               "第几个周本": _to_pos_int(s.get("index")) or 1,
               "打几次": COUNT,
               "难度等级": max_boss_level(automas_dir=self.automas_dir),
               "本周已打": s.get("done_week") == week}
        if isinstance(s.get("plan"), dict):
            out["轮换计划"] = _plan_summary(s["plan"])
        return out

    def configure(self, *, index: "int | None" = None,
                  name: "str | None" = None, domain: "str | None" = None) -> tuple[bool, str]:
        s = self._load()
        limit = weekly_boss_count(automas_dir=self.automas_dir)
        if index is not None:
            parsed = _to_pos_int(index) if isinstance(index, (int, str)) and not isinstance(index, bool) else None
            if parsed is None:
                return False, f"周本序号 {index!r} 不像话（应在 1~{limit}）"
            if not 1 <= parsed <= limit:
                return False, f"周本序号 {index} 不像话（应在 1~{limit}）"
            if s.get("index") != parsed:
                s["name"] = ""
            s["index"] = parsed
            # 手动改目标优先，清掉自动轮换计划与旧目标核对名避免冲突。
            s.pop("plan", None)
            s.pop("domain", None)
            s.pop("expected_name", None)
        if name is not None:
            clean_name = str(name).strip()
            if clean_name:
                s["name"] = clean_name
                s["expected_name"] = clean_name
                s.pop("plan", None)
        if domain is not None:
            clean_domain = str(domain).strip()
            if clean_domain:
                s["domain"] = clean_domain
                s.pop("plan", None)
        self._save(s)
        _sync_target_file(self.state_dir, s)
        idx = self.settings()["第几个周本"]
        if nm := str(s.get("name") or "").strip():
            return True, f"周本：打 {nm}（第 {idx} 个）"
        return True, f"周本：打第 {idx} 个"

    def set_plan(self, steps: list[dict], *, return_to: "dict | None" = None,
                 start_next_week: bool = False, now: "datetime | None" = None) -> tuple[bool, str]:
        """登记多周轮换刷取计划，每完成一整周（领满 3 次）自动计数并推进，刷完自动换回原周本。"""
        if not isinstance(steps, list) or not steps:
            return False, "周本轮换计划至少要给 1 个目标"
        limit = weekly_boss_count(automas_dir=self.automas_dir)
        norm_steps: list[dict] = []
        for raw in steps:
            if not isinstance(raw, dict):
                return False, "周本轮换计划条目格式不对"
            idx = _to_pos_int(raw.get("index"))
            wks = _to_pos_int(raw.get("weeks"))
            if idx is None or not 1 <= idx <= limit:
                return False, f"周本序号 {raw.get('index')!r} 超出范围（1~{limit}）"
            if wks is None or wks < 1:
                return False, f"周数 {raw.get('weeks')!r} 必须为正整数"
            norm_steps.append({
                "index": idx,
                "name": str(raw.get("name") or "").strip(),
                "domain": str(raw.get("domain") or "").strip(),
                "weeks": wks,
                "done_weeks": 0,
            })
        ref = now or datetime.now(tz=SERVER_TZ)
        week = week_key(ref)
        s = self._load()
        if return_to is None:
            ret = {
                "index": _to_pos_int(s.get("index")) or 1,
                "name": str(s.get("name") or "").strip(),
                "domain": str(s.get("domain") or "").strip(),
            }
        else:
            ridx = _to_pos_int(return_to.get("index"))
            if ridx is None or not 1 <= ridx <= limit:
                return False, f"回归周本序号 {return_to.get('index')!r} 超出范围（1~{limit}）"
            ret = {
                "index": ridx,
                "name": str(return_to.get("name") or "").strip(),
                "domain": str(return_to.get("domain") or "").strip(),
            }
        start_week = week_key(ref + timedelta(days=7)) if start_next_week else ""
        s["plan"] = {"start_week": start_week, "steps": norm_steps, "return_to": ret}
        _sync_plan(s, week)
        self._save(s)
        _sync_target_file(self.state_dir, s)
        return True, f"周本轮换计划已登记：{_plan_summary(s['plan'])}"

    def clear_plan(self) -> tuple[bool, str]:
        """取消多周轮换计划（保留当前周本序号）。"""
        s = self._load()
        had = s.pop("plan", None) is not None
        s.pop("domain", None)
        s.pop("expected_name", None)
        self._save(s)
        _sync_target_file(self.state_dir, s)
        return True, "周本轮换计划已取消" if had else "当前没有周本轮换计划"

    def week_line(self, now: "datetime | None" = None) -> str:
        """周一新周通知里的周本状态行。"""
        v = self.settings(now)
        what = v["名字"] or f"第 {v['第几个周本']} 个"
        tail = f"（{v['轮换计划']}）" if v.get("轮换计划") else ""
        if v["本周已打"]:
            return f"{self.NAME}：{what} 本周三次已领满，暂停到下周一{tail}"
        return f"{self.NAME}：{what}，本周还没领满{tail}"

    def on_success(self, now: "datetime | None" = None, since: "datetime | None" = None) -> str:
        """仅在日志读取到剩余 0 次时记成「本周已打」并推进多周计划；读不到次数宁可不记并记 WARNING。"""
        ref = now or datetime.now(tz=SERVER_TZ)
        s = self._load()
        week = week_key(ref)
        if s.get("done_week") == week:
            return ""
        text = _okww_log_text()
        scoped = None if text is None else _since(text, since)
        if scoped is not None and (nm := name_from_log(scoped)):
            if s.get("name") != nm:
                s["name"] = nm
                self._save(s)
        left = None if scoped is None else left_after_claims(scoped)
        if left is None:
            log.warning("周本：这趟打完了，但读不到本周剩余次数，没记成打完；下一趟再看，一直读不到就一直不记")
            return ""
        if left > 0:
            log.info("周本：本周还剩 %d 次没领，开关继续挂着", left)
            return f"{self.NAME}：这趟领了，本周还剩 {left} 次没领，下一趟接着打"
        s["done_week"] = week
        plan_note = ""
        plan = s.get("plan")
        if isinstance(plan, dict) and (not plan.get("start_week") or week >= str(plan["start_week"])):
            steps = plan.get("steps") or []
            cur = next((st for st in steps if int(st.get("done_weeks") or 0) < int(st.get("weeks") or 1)), None)
            if cur is not None and cur.get("last_week") != week:
                cur["done_weeks"] = int(cur.get("done_weeks") or 0) + 1
                cur["last_week"] = week
                cur_label = str(cur.get("name") or f"第 {cur.get('index')} 个")
                if cur["done_weeks"] < int(cur.get("weeks") or 1):
                    plan_note = f"（{cur_label} {cur['done_weeks']}/{cur['weeks']} 周）"
                else:
                    nxt = next((st for st in steps if int(st.get("done_weeks") or 0) < int(st.get("weeks") or 1)), None)
                    if nxt is not None:
                        s["index"] = _to_pos_int(nxt.get("index")) or 1
                        s["name"] = str(nxt.get("name") or "")
                        s["expected_name"] = str(nxt.get("name") or "")
                        s["domain"] = str(nxt.get("domain") or "")
                        nxt_label = str(nxt.get("name") or f"第 {s['index']} 个")
                        plan_note = f"，{cur_label} {cur['weeks']}/{cur['weeks']} 周已完成，下周自动切换为 {nxt_label}（第 {s['index']} 个）"
                    else:
                        ret = plan.get("return_to") or {}
                        s["index"] = _to_pos_int(ret.get("index")) or 1
                        s["name"] = str(ret.get("name") or "")
                        s["expected_name"] = str(ret.get("name") or "")
                        s["domain"] = str(ret.get("domain") or "")
                        s.pop("plan", None)
                        ret_label = str(s["name"] or f"第 {s['index']} 个")
                        plan_note = f"，轮换计划全部完成，下周自动换回原来的 {ret_label}（第 {s['index']} 个）"
        self._save(s)
        _sync_target_file(self.state_dir, s)
        log.info("本周周本三次已领满，待脚本停下后摘掉（周一 04:00 后恢复）%s", plan_note)
        return f"{self.NAME}：本周三次已领满，暂停到下周一{plan_note}"

    def enforce(self, now: "datetime | None" = None) -> bool:
        """幂等对齐母本开关：未领满则写好周本传送目标并挂上附加任务，已领满则摘掉。"""
        ref = now or datetime.now(tz=SERVER_TZ)
        s = self._load()
        week = week_key(ref)
        if _sync_plan(s, week):
            self._save(s)
        _sync_target_file(self.state_dir, s)
        want_on = s.get("done_week") != week

        daily_f = _file(self.automas_dir, DAILY)
        daily = _read(daily_f)
        if daily is None:
            if self._last_error != "no-master":
                log.warning("找不到 OK-WW 母本 %s，周本开关没法改", DAILY)
                self._last_error = "no-master"
            return False

        from ark_relay.core import engine as _engine  # noqa: PLC0415
        if _engine.script_config_open():
            if self._last_error != "config-open":
                log.info("AUTO-MAS 正在编辑脚本设置，本轮暂缓修改鸣潮周本母本配置")
                self._last_error = "config-open"
            return False

        tasks = list(daily.get(KEY) or [])
        has = TASK_NAME in tasks
        changed = False

        # 先把 FarmEchoTask.json 的周本传送目标写好并读回核实，再挂进 DailyTask.json；
        # 避免 Teleport to Boss='No' 时被上游 validate_additional_tasks 在登录前直接报错拦停整个日常。
        farm_error = ""
        farm_ok = True
        if want_on:
            farm_f = _file(self.automas_dir, FARM)
            farm = _read(farm_f)
            want = {"Teleport to Boss": WEEKLY,
                    "Which Weekly Boss to Teleport": _to_pos_int(s.get("index")) or 1,
                    "Repeat Farm Count": COUNT,
                    "Boss Level": max_boss_level(automas_dir=self.automas_dir)}
            if farm is None:
                farm_ok, farm_error = False, "no-farm"
                if self._last_error != farm_error:
                    log.warning("周本要挂上，但读不了 OK-WW 母本 %s，传送目标没写；"
                                "周本先不挂（挂着没目标，上游会让整个日常在登录前报错）", FARM)
            elif any(farm.get(k) != v for k, v in want.items()):
                farm.update(want)
                back = _read(farm_f) if _write(farm_f, farm, state_dir=self.state_dir) else None
                if back is not None and all(back.get(k) == v for k, v in want.items()):
                    changed = True
                else:
                    farm_ok, farm_error = False, "farm-write"
                    if self._last_error != farm_error:
                        log.warning("周本的传送设置写不进 %s（或读回来不对），周本先不挂", FARM)

        list_it = want_on and farm_ok
        if list_it and not has:
            tasks.append(TASK_NAME)
        elif not list_it and has:
            tasks.remove(TASK_NAME)
        if list_it != has:
            daily[KEY] = tasks
            if not _write(daily_f, daily, state_dir=self.state_dir):
                log.warning("周本开关写不进 %s", DAILY)
                self._last_error = farm_error or "daily-write"
                return False
            changed = True

        if changed:
            log.info("周本已%s（第 %s 个，打 %s 次）",
                     "挂上" if list_it else "摘掉", s.get("index") or 1, COUNT)
        self._last_error = farm_error
        return changed
