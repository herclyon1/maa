"""收工前的体检：本地补丁在不在、配置有没有被临时改动留下、明早能不能跑。

    scripts/mac/winrun.sh --py scripts/mac/lib/healthcheck.py

**为什么值得留着**：2026-08-26 那一夜改了十几处（三条 OK-WW 源码补丁、
一堆临时配置、两个队列），全靠脑子记「哪些改回来了」必然漏。这份脚本把
「应该是什么样」写死成断言，跑一遍就知道有没有欠账。

写它的时候自己踩了两个坑，都留在注释里：
* 找 `run_additional_tasks` 不带 `self.` 前缀会匹配到定义处，位置比错；
* AUTO-MAS 更新包下不完是**设计内**的（600 秒放弃、留到下次开机），
  不能算失败——把它和真正的未确认项分开。
"""
import json
import re
import sys
import urllib.request
from datetime import timedelta
from pathlib import Path

from arklog import RELAY_LOG, mtime, server_today, since
# 顶格 import：winrun.sh --py 按顶格 import 语句把同目录模块一起送上机（host_env.py 随之上机）
from host_env import mas_base
from relay_code import use_relay_code

use_relay_code()   # the installed relay's version folder, not the old copy in ProgramData

OK, BAD = [], []


def check(name, cond, detail=""):
    (OK if cond else BAD).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {detail}" if detail else ""))


def game_week(ts: float) -> str:
    """The game-week marker AUTO-MAS writes to Data.AnnihilationCompletedWeek: the
    ISO week of the UTC+4 game day (machine time is UTC+8, so minus 4 hours)."""
    import datetime as _dt  # noqa: PLC0415
    y, w, _ = _dt.date.fromtimestamp(ts - 4 * 3600).isocalendar()
    return f"{y:04d}-W{w:02d}"


def annihilation_check(info: dict, data: dict, week: str) -> tuple:
    """(ok, detail) for MAA's annihilation switch since the 2026-10-11 hand-over.

    AUTO-MAS keeps the week (Data.AnnihilationCompletedWeek) and leaves the switch
    on the map; it never sets "Close". So a "Close" is a hand-closed switch nobody
    reopens - wrong unless this week is already done (the relay's boot alarm,
    annihilation.WeeklyGate.switch_off_line, uses the same rule).
    """
    switch, done = info.get("Annihilation"), data.get("AnnihilationCompletedWeek")
    ok = switch != "Close" or done == week
    return ok, f"开关 {switch!r}，本周 {week}，调度程序记的已打满周 {done!r}"


def read_modes(state_dir: Path) -> dict:
    """只读读取中继状态库 state.db 里的 modes（唯一真源；读不出就照实报错，不退回别的文件）。"""
    from ark_relay.core import statestore as _ss  # noqa: PLC0415
    got = _ss.StateStore(state_dir, read_only=True).section("modes")
    return got if isinstance(got, dict) else {}


def post(path, body=None):
    # 在游戏机本机上跑，连本机的 AUTO-MAS；端口认 ARK_MAS_PORT，没设时是默认的 36163
    req = urllib.request.Request(f"{mas_base('127.0.0.1')}{path}",
                                 data=json.dumps(body or {}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


print("=== 1. OK-WW 本地改动（都在 ok_tasks/ark_overrides.py 里，源文件必须是上游原样）===")
# OK-WW's source is never patched (the changes are an ok_tasks extension bound at OK-WW start-up,
# which writes C:\ProgramData\ark-okww-overlay.json): the truth is that report plus a pristine source tree.
work = Path(r"D:\ark\okww\data\apps\ok-ww\working\src\task")
from ark_relay.features import okww_overlay                 # noqa: E402
_ov = okww_overlay.target(r"D:\ark\okww")
check("覆盖文件在位且和仓库一致",
      _ov is not None and _ov.is_file()
      and _ov.read_text(encoding="utf-8") == okww_overlay.source_text(), str(_ov))
_rep = okww_overlay.last_report()
_need = {"DailyTask.run", "DailyTask.run_additional_tasks", "NightmareNestTask.find_nest",
         "NightmareNestTask.get_nest_to_go", "NightmareNestTask.run",
         "BaseWWTask.click_on_book_target"}
_applied = set(_rep.get("applied") or [])
check("上次启动时全部绑定成功（没有跳过、没有报错）",
      bool(_rep) and not _rep.get("skipped") and not _rep.get("error") and _need <= _applied,
      f"绑定 {len(_applied)} 条，跳过 {_rep.get('skipped')}，报错 {_rep.get('error') or '无'}，"
      f"缺 {sorted(_need - _applied) or '无'}")
daily, nest, domain, combat = ((work / f"{n}.py").read_text(encoding="utf-8", errors="replace")
                               for n in ("DailyTask", "NightmareNestTask", "DomainTask", "BaseCombatTask"))
# The old in-source patches must not have crept back: a marker here means an
# upstream file was edited again, and the next OK-WW update would half-apply.
check("源文件里没有残留的旧补丁（巢穴 / 领奖 / 副本 / 主C）",
      "_next_nest_with_progress" not in nest and "Only Farm These Nests" not in nest
      and "ark_" not in daily and "ark:" not in domain
      and "_starved_main_dps_target" not in combat)
# Against OK-WW's own git checkout: nothing of ours edits that file any more
# (okww_overlay.nest_source_pristine).
check("巢穴源文件 = OK-WW 官方当前版原样", *okww_overlay.nest_source_pristine(Path(r"D:\ark\okww")))

print("\n=== 2. OK-WW 配置是不是我们要的那套 ===")
# 读**母本**：快速配置已关，AUTO-MAS 每轮把母本整个拷给 OK-WW，
# MAS API 里那几个字段不再驱动运行。2026-08-29 之前这里读 OK-WW 自己目录
# 那份、而且期望「回到默认」——正好和死命令 okww-only-nanqiu 反着来，
# 对着正确的配置天天喊狼来了。
from ark_relay.core.config import master_config_dir            # noqa: E402
_mdir = master_config_dir(r"D:\ark\automas", "DailyTask.json")
cfg = json.loads((_mdir / "NightmareNestTask.json").read_text(encoding="utf-8"))
daily = json.loads((_mdir / "DailyTask.json").read_text(encoding="utf-8"))
from ark_relay.core.mastercfg import ONLY_NESTS, nest_names  # noqa: E402
check(f"巢穴：只刷{'、'.join(ONLY_NESTS)}",
      nest_names(cfg.get("Only Farm These Nests")) == list(ONLY_NESTS),
      f"实际 {cfg.get('Only Farm These Nests')!r}")
# What the master says is the intent; whether the last run obeyed it is a
# separate fact (09-10..09-13: master right, every run farmed all four nests).
from ark_relay.features import outcome                          # noqa: E402
_last = outcome.latest_okww_run_log(r"D:\ark\automas\history")
_ftxt = _last[1] if _last else ""
_fbad = [c for c in outcome.nest_filter_checks(_ftxt, ",".join(ONLY_NESTS)) if not c.ok]
check(f"巢穴：上一趟真的只进了{'、'.join(ONLY_NESTS)}（按运行日志）",
      _last is not None and not _fbad,
      "没有运行日志" if _last is None else "；".join(f"{c.label}：{c.detail}" for c in _fbad) or "")
# Every override, judged by trigger-vs-effect on the last run (not by the binding report).
import time as _time                                   # noqa: E402
_shots = Path(r"D:\ark\okww\data\apps\ok-ww\working\screenshots")
_today = _time.strftime("%Y-%m-%d")
_shot_today = any(_time.strftime("%Y-%m-%d", _time.localtime(p.stat().st_mtime)) == _today
                  for p in _shots.glob("*tacet_drops*")) if _shots.is_dir() else False
_run_day = _time.strftime("%Y-%m-%d", _time.localtime(_last[0].stat().st_mtime)) if _last else ""
for _c in outcome.patch_effect_checks(_ftxt, _shot_today if _run_day == _today else None):
    check(_c.label + "（按上一趟日志）", _c.ok, _c.detail)
check("巢穴：只刷残象聚落（不碰梦魇拔除）",
      cfg.get("Which to Farm") == ["Tacet Discord Nest"],
      f"实际 {cfg.get('Which to Farm')!r}")
check("巢穴：走刷满模式（附加任务里有 Auto Farm all Nightmare Nest）",
      "Auto Farm all Nightmare Nest" in (daily.get(
          "Additional Tasks to Run After Daily Task") or []),
      f"实际 {daily.get('Additional Tasks to Run After Daily Task')!r}")
scripts = post("/api/scripts/get")["data"]
sid = next(k for k, v in scripts.items()
           if "ok" in str((v.get("Info") or {}).get("Name") or "").lower())
u = next(iter(post("/api/scripts/user/get", {"scriptId": sid})["data"].values()))
# 「每日声骸」这个开关在刷满模式下不再生效（DailyTask 的 if/elif，
# condition1 优先），留着不碍事，所以只报状态、不当失败。
print(f"  ·  每日声骸开关（刷满模式下不生效）= "
      f"{daily.get('Farm Nightmare Nest for Daily Echo')}")
# What he farms is his choice, not a health item (2026-09-11: 「管好程序会不会出
# bug就行，管我刷什么干嘛」). Shown for information only; the phone page is where
# it gets changed. The two fields are independent settings.
print(f"  ·  体力去处 Which to Farm = {daily.get('Which to Farm')!r}；"
      f"材料 Material Selection = {daily.get('Material Selection')!r}（只显示，不判）")

print("\n=== 3. MAA 关键配置（826 事故相关）===")
from ark_relay.core import mastercfg as _mastercfg            # noqa: E402
mid = next(k for k, v in scripts.items()
           if (v.get("Info") or {}).get("Name") == "MAA")
m = next(iter(post("/api/scripts/user/get", {"scriptId": mid})["data"].values()))
_mi = _mastercfg.info_view(m)
_mt = m.get("Task") or {}
# Stage and medicine count are his choices, shown for information only. The
# 「用户要求不吃药」 check that stood here from 09-03 was never asked for - I had
# read the value 0 of the day as a rule (2026-09-11: 「谁跟你说的？」).
print(f"  ·  关卡 Info.Stage = {_mi.get('Stage')!r}（StageMode={_mi.get('StageMode')!r}）"
      f"；理智药 MedicineNumb = {_mi.get('MedicineNumb')!r}（只显示，不判）")
check("活动关优先＝关（826 的元凶）", _mt.get("IfActivityFirst") is False)
check("剿灭开关在关卡上（关闭又没打满本周才算错）",
      *annihilation_check(_mi, m.get("Data") or {}, game_week(_time.time())))
check("理智作战开着", _mt.get("IfFight") is True)

print("\n=== 4. 明早能不能跑 ===")
q = post("/api/queue/get")["data"]
for qid, qq in q.items():
    info = qq["Info"]
    times = post("/api/queue/time/get", {"queueId": qid})["data"]
    items = post("/api/queue/item/get", {"queueId": qid})["data"]
    t0 = next(iter(times.values()))["Info"]
    check(f"队列「{info['Name']}」{t0['Time']} 启用",
          info.get("TimeEnabled") and t0.get("Enabled"),
          f"{len(items)} 个脚本，{len(t0.get('Days') or [])} 天")

print("\n=== 5. 中继 ===")
# 「在动」按最后写入离现在多久实判（原来第一个参数写死 True，死了三周也是绿勾）。
# 中继开着机时每趟队列、每次开机都写日志；三小时一行没写就该看一眼它还在不在。
RELAY_LOG_FRESH_S = 3 * 3600
try:
    _log_age = _time.time() - Path(RELAY_LOG).stat().st_mtime
    check("日志在动（三小时内写过）", _log_age <= RELAY_LOG_FRESH_S,
          f"最后写入 {mtime(RELAY_LOG)}，{int(_log_age // 60)} 分钟前")
except OSError as _exc:
    check("日志在动（三小时内写过）", False, f"读不到 relay.log：{type(_exc).__name__}: {_exc}")
# 今天 00:45 起的日志；00:45 之前跑就看昨天 00:45 起的（原来写死今天 00:45，凌晨跑必抛「起点还没到」崩掉）。
# 窗口里一行没有不算崩：下面每一项按空表判，该失败的照样失败。
_lt = _time.localtime()   # 跑在机器上 = 机器的钟；日期取 arklog.server_today()（winrun 的时间闸门）
_from_day = server_today() if (_lt.tm_hour, _lt.tm_min) >= (0, 45) else server_today() - timedelta(days=1)
try:
    recent = since(RELAY_LOG, "00:45", on=_from_day, allow_empty=True)
except (OSError, ValueError) as _exc:
    check("读得出今天的 relay.log", False, f"{type(_exc).__name__}: {_exc}")
    recent = []
# 中继每算出一个新的下一时刻就记「下一个闹钟 HH:MM <原因>」（automas_keeper，原因取自 engine.next_deadline：
# 核对队列「早班」09:00 是否漏跑 / 有没有缺项、日报截止）。「检查点 09:00」是 10-10 删掉的旧文案，只为认旧日志留着。
alarms = [l for l in recent
          if ("下一个闹钟 " in l and ("核对队列「" in l or "日报截止" in l)) or "检查点 09:00" in l]
check("已武装明早的闹钟", bool(alarms),
      alarms[-1].rstrip()[-60:] if alarms else "今天的日志里没有「下一个闹钟 … 核对队列 / 日报截止」")
# AUTO-MAS 更新包下不完是**设计内**的：600 秒放弃、留到下次开机装，
# 不留半截状态。除它之外的未确认项才算问题。
unconfirmed = [l for l in recent if "预更新：" in l and "没" in l
               and "AUTO-MAS" not in l and "无需更新" not in l
               and "没有拿控制台令牌的权限" not in l]
check("预更新除 AUTO-MAS 下载超时外没有别的未确认项",
      not unconfirmed, "；".join(x[-60:] for x in unconfirmed) or "无")
# 「无需更新」也是干净的；只有既没装成、也没说放弃才算问题。
check("AUTO-MAS 预更新有明确结论（装了 / 无需更新 / 干净放弃）",
      any(("留到下次开机再装" in l or "无需更新" in l or "已更新" in l)
          and "AUTO-MAS" in l for l in recent))
# Every ERROR / CRITICAL the relay writes is a fault by definition, and so is a traceback that
# escaped without one - list them, do not let them hide.
errors = [l for l in recent if re.search(r" (ERROR|CRITICAL) ", l[:40]) or l.startswith("Traceback")]
check("今天 relay.log 没有 ERROR / CRITICAL / Traceback 行", not errors,
      "；".join(x.rstrip()[:90] for x in errors[:5]) or "无")
# Since v5.5.0-beta.6 AUTO-MAS needs 20-25 s of bootstrap before its API opens;
# the relay now waits for it. A boot where it still had to be killed and
# relaunched, or never came up, is worth a look even when the queue ran.
revive = [l for l in recent if "秒内接口仍不通" in l or "杀掉重拉" in l]
check("今天每次开机 AUTO-MAS 都自己起来了（没等到要杀重拉）", not revive,
      "；".join(x.rstrip()[:90] for x in revive[:3]) or "无")

print("\n=== 6. 会让机器整夜不关的一次性开关 ===")
# 「下次跑完不关机」 is spent at the next queue run's shutdown and never expires, so it is checked before signing off.
try:
    _state_dir = Path(r"C:\ProgramData\ark-relay\state")
    _modes = read_modes(_state_dir)
    _skip = bool(_modes.get("skip_next_shutdown"))
    check("「下次跑完不关机」没留着", not _skip,
          "留着！下一趟早班/晚班跑完不会关机，机器开到再下一趟跑完——不想要就趁还没用上用手机页或 order.sh 撤回" if _skip else "")
    _dbg = _modes.get("debug_until")
    check("调试模式没留着", not _dbg,
          f"留着，到 {_dbg}——跑完就不关机" if _dbg else "")
    _ah = _modes.get("alarm_hold")
    check("故障留机锁没留着", not _ah,
          f"留着，到 {_ah.get('until') if isinstance(_ah, dict) else _ah}——未修完故障期间不关机" if _ah else "")
except Exception as _exc:  # noqa: BLE001
    check("读得到状态库里的 modes", False, f"{type(_exc).__name__}: {_exc}")
# A test window left open turns the user's own manual runs into 「test, not
# counted」 in the daily report (run-one.sh --test / test-off, 2026-09-14).
try:
    _tw = Path(r"C:\ProgramData\ark-relay\state\test-windows.json")
    _w = json.loads(_tw.read_text(encoding="utf-8")) if _tw.is_file() else []
    _open = [x for x in _w if isinstance(x, dict) and x.get("until") is None]
    check("测试窗口没开着", not _open,
          (f"开着（{_open[0].get('since')} 起）——这期间的记录不进日报正文，跑 run-one.sh test-off"
           + (f"；调试模式是这个窗口开的（到 {_open[0].get('debug_set')}），test-off 时一起关"
              if _open[0].get("debug_set") else "")) if _open else "")
except Exception as _exc:  # noqa: BLE001
    check("读得到测试窗口文件", False, f"{type(_exc).__name__}: {_exc}")

print(f"\n{'=' * 46}\n通过 {len(OK)} 项" + (f"，失败 {len(BAD)} 项：{BAD}" if BAD else "，全部通过"))
# 有失败就以 1 退出（原来打印完「失败 N 项」照样回 0，调用方当成体检通过）
sys.exit(1 if BAD else 0)
