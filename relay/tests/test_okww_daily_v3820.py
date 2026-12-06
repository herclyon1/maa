"""OK-WW v3.8.20 起上游把「刷全部梦魇聚落」挪到刷体力（和领日常）之后（DailyTask.run）；覆盖层要让它照旧
在刷体力之前跑完一次，上游后面那次不再重刷（12-06 早班实机：09:19 先刷了体力、09:25 才进聚落）。

这里用上游 v3.8.20 / v3.7.14 的 DailyTask.run 原文驱动覆盖层的 DailyTask / NightmareNestTask 钩子，核：
- 聚落在读日常和刷体力之前跑，一趟日常只跑一次（上游刷体力后那次跳过）；
- 聚落出错不拖垮刷体力和领奖，TaskDisabledException 照常中断；
- 日常结束（含中断）后单独跑聚落任务不受影响；
- 没勾「刷全部聚落」时不提前跑，「每日声骸用聚落」（run_capture_mode）位置不变；
- v3.7.14（上游本来就在刷体力前跑）不重复跑。
"""
from __future__ import annotations

import sys
import textwrap
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _fakes import _Any2
from _parts import check, fx_dir, run_parts

# 上游 ok-wuthering-waves v3.8.20 src/task/DailyTask.py:89-172（DailyTask.run），逐字。
UPSTREAM_V3820_RUN = '''
    def run(self):
        self.validate_additional_tasks()

        WWOneTimeTask.run(self)
        self.logged_in = False
        self.ensure_main(time_out=180)

        used_stamina, daily_reward_ready = self.open_daily()
        need_stamina = not daily_reward_ready and used_stamina < 180
        target = self.config.get('Which to Farm', self.support_tasks[0])
        additional_tasks = self.config.get(ADDITIONAL_TASKS) or []
        farm_all_nests = AUTO_FARM_NIGHTMARE_NEST in additional_tasks
        cultivation_task = self.get_task_by_class(CultivationTask) if target == CULTIVATION_TARGET else None
        if target == CULTIVATION_TARGET and cultivation_task is None:
            # CultivationTask is only registered for zh_CN (supported_languages).
            self.log_info(self.tr('Cultivation Target requires Simplified Chinese; farming Tacet Suppression instead.'),
                          notify=True)
            target = self.support_tasks[0]
        farm_daily_echo = (
            self.config.get('Farm Nightmare Nest for Daily Echo')
            and not daily_reward_ready
            and target != self.support_tasks[0]
            # The cultivation target already clears its echo set Nightmare Nest when it runs.
            and not (cultivation_task and need_stamina and cultivation_task.nightmare_enabled())
        )

        tacet_farmed = False
        if need_stamina:
            if target == self.support_tasks[0]:
                spent = self.get_task_by_class(TacetTask).farm_tacet(
                    daily=True, used_stamina=used_stamina, config=self.config)
                tacet_farmed = spent > 0
            elif target == CULTIVATION_TARGET:
                try:
                    spent = cultivation_task.farm_cultivation(daily=True, used_stamina=used_stamina)
                    tacet_farmed = spent > 0
                except TaskDisabledException:
                    raise
                except Exception as e:
                    self.log_error(self.tr('CultivationTask Failed'), e)
                    self.ensure_main(time_out=180)
            elif target == self.support_tasks[1]:
                self.get_task_by_class(ForgeryTask).farm_forgery(daily=True, used_stamina=used_stamina,
                                                                 config=self.config)
            else:
                self.get_task_by_class(SimulationTask).farm_simulation(daily=True, used_stamina=used_stamina,
                                                                       config=self.config)
            self.sleep(4)

        if tacet_farmed:
            self.claim_daily()

        if farm_all_nests or farm_daily_echo:
            nightmare_task = self.get_task_by_class(NightmareNestTask)
            try:
                if not tacet_farmed:
                    # Keep the guidebook open for the daily reward claim.
                    nightmare_task.ensure_main = lambda *args, **kwargs: None
                if farm_all_nests:
                    self.log_debug('Auto Farm all Nightmare Nest')
                    self.run_task_by_class(NightmareNestTask)
                else:
                    self.log_debug('Farm Nightmare Nest for Daily Echo')
                    nightmare_task.run_capture_mode()
            except TaskDisabledException:
                raise
            except Exception as e:
                self.log_error(self.tr('NightmareNestTask Failed'), e)
                self.screenshot('NightmareNestTask')
                self.ensure_main(time_out=180)
            finally:
                if not tacet_farmed:
                    nightmare_task.__dict__.pop('ensure_main', None)

        if not tacet_farmed:
            self.claim_daily()

        self.claim_mail()
        self.sleep(1)
        self.claim_battle_pass()
        self.run_additional_tasks()
        if self.config.get(USE_ECHO_BOX_FOR_DAILY, False):
            self.complete_daily_with_echo_box()
        self.log_info(self.tr('Daily Task Completed'), notify=True)
'''

NEST_ALL = "Auto Farm all Nightmare Nest"
ADDITIONAL = "Additional Tasks to Run After Daily Task"
SUPPORT = ["Tacet Suppression", "Forgery Challenge", "Simulation Challenge", "Cultivation Target"]
FARMS = ("farm_tacet", "farm_forgery", "farm_simulation")
SKIP_LINE = "nightmare nest: 这一趟日常在刷体力前已经刷过聚落，这次不再刷"


def _upstream_run(version: str):
    """上游某版 DailyTask.run 的原文，编进一个能找到假世界里各个类和常量的模块。"""
    if version == "v3.8.20":
        body = UPSTREAM_V3820_RUN
    else:
        import ast  # noqa: PLC0415
        text = (fx_dir(Path(__file__), "gamesim") / "upstream" / f"okww-{version}" / "src" / "task"
                / "DailyTask.py.txt").read_text(encoding="utf-8")
        cls = next(c for c in ast.parse(text).body if isinstance(c, ast.ClassDef) and c.name == "DailyTask")
        fn = next(f for f in cls.body if isinstance(f, ast.FunctionDef) and f.name == "run")
        body = "".join(text.splitlines(keepends=True)[fn.lineno - 1:fn.end_lineno])
    return textwrap.dedent(body)


class _World:
    """贴近上游的最小假 OK-WW：类、模块、事件流水。"""

    def __init__(self, version="v3.8.20"):
        self.ev: list = []
        world = self

        class Disabled(Exception):
            pass

        class Revived(Exception):
            pass

        class BaseWWTask(metaclass=_Any2):
            def __init__(self):
                self.info, self.logs, self.shots = {}, [], []
                self.config = {}

            def log_info(self, msg, notify=False):
                self.logs.append(msg)

            def log_error(self, msg, exception=None):
                self.logs.append(msg)

            def log_debug(self, msg):
                pass

            def screenshot(self, name):
                self.shots.append(name)

            def sleep(self, s):
                pass

            def info_set(self, k, v):
                self.info[k] = v

            def tr(self, s):
                return s

            def ensure_main(self, time_out=30):
                world.ev.append(("ensure_main", type(self).__name__))

            def get_task_by_class(self, cls):
                return world.tasks[cls]

            def run_task_by_class(self, cls):
                # ok-script 3.0.18 ok/task/task.py:1048-1058，逐行照搬
                task = self.get_task_by_class(cls)
                old_info = task.info
                task.info = self.info
                try:
                    task.run()
                except Exception as e:
                    self.log_error(f'run_task_by_class {cls}', e)
                    raise
                finally:
                    task.info = old_info

        class WWOneTimeTask:
            def run(self):
                world.ev.append("login")

        class TacetTask(BaseWWTask):
            spent = 60

            def farm_tacet(self, daily=False, used_stamina=0, config=None, max_recovery_retries=3):
                world.ev.append("farm_tacet")
                return self.spent

        class ForgeryTask(BaseWWTask):
            def farm_forgery(self, daily=False, used_stamina=0, config=None):
                world.ev.append("farm_forgery")

        class SimulationTask(BaseWWTask):
            def farm_simulation(self, daily=False, used_stamina=0, config=None):
                world.ev.append("farm_simulation")

        class CultivationTask(BaseWWTask):
            pass

        FarmEchoTask = _Any2("FarmEchoTask", (BaseWWTask,), {})

        class NestTarget:
            pass

        class NightmareNestTask(BaseWWTask):
            error = None

            def run(self):
                world.ev.append("nest")
                if self.error is not None:
                    raise self.error

            def run_capture_mode(self):
                world.ev.append("nest_capture")

        class DailyTask(BaseWWTask):
            def validate_additional_tasks(self):
                return True

            def open_daily(self):
                world.ev.append("open_daily")
                return self.used, self.ready

            def run_additional_tasks(self):
                world.ev.append("additional")

            def claim_daily(self):
                world.ev.append("claim_daily")

            def claim_mail(self):
                world.ev.append("claim_mail")

            def claim_battle_pass(self):
                world.ev.append("claim_battle_pass")

            def complete_daily_with_echo_box(self):
                world.ev.append("echo_box")

        up = {
            "WWOneTimeTask": WWOneTimeTask, "TacetTask": TacetTask, "ForgeryTask": ForgeryTask,
            "SimulationTask": SimulationTask, "CultivationTask": CultivationTask,
            "NightmareNestTask": NightmareNestTask, "TaskDisabledException": Disabled,
            "ADDITIONAL_TASKS": ADDITIONAL, "AUTO_FARM_NIGHTMARE_NEST": NEST_ALL,
            "CULTIVATION_TARGET": SUPPORT[3], "USE_ECHO_BOX_FOR_DAILY": "Use Echo Box for Daily Echo",
        }
        exec(compile(_upstream_run(version), f"upstream-{version}-DailyTask.run", "exec"), up)
        DailyTask.run = up["run"]

        self.Disabled = Disabled
        self.classes = types.SimpleNamespace(
            BaseWWTask=BaseWWTask, DailyTask=DailyTask, TacetTask=TacetTask, ForgeryTask=ForgeryTask,
            SimulationTask=SimulationTask, CultivationTask=CultivationTask, NightmareNestTask=NightmareNestTask)
        self.modules = {
            "ok": types.SimpleNamespace(
                TaskDisabledException=Disabled,
                Logger=types.SimpleNamespace(get_logger=lambda n: types.SimpleNamespace(
                    info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None))),
            "src": types.ModuleType("src"), "src.task": types.ModuleType("src.task"),
            "src.task.BaseCombatTask": types.SimpleNamespace(CharRevivedException=Revived),
            "src.task.BaseWWTask": types.SimpleNamespace(BaseWWTask=BaseWWTask),
            "src.task.WWOneTimeTask": types.SimpleNamespace(WWOneTimeTask=WWOneTimeTask),
            "src.task.FarmEchoTask": types.SimpleNamespace(FarmEchoTask=FarmEchoTask),
            "src.task.DailyTask": types.SimpleNamespace(DailyTask=DailyTask),
            "src.task.TacetTask": types.SimpleNamespace(TacetTask=TacetTask),
            "src.task.ForgeryTask": types.SimpleNamespace(ForgeryTask=ForgeryTask),
            "src.task.SimulationTask": types.SimpleNamespace(SimulationTask=SimulationTask),
            "src.task.NightmareNestTask": types.SimpleNamespace(NightmareNestTask=NightmareNestTask,
                                                                NestTarget=NestTarget),
        }
        self.tasks: dict = {}

    def install(self):
        """覆盖层原文跑进一个新命名空间：它末尾的安装段在假 OK-WW 上装好全部钩子。
        假模块留在 sys.modules 里给钩子运行时用（run_parts 每段结束会还原 sys.modules）。"""
        from ark_relay.features import okww_overlay  # noqa: PLC0415
        sys.modules.update(self.modules)
        ns: dict = {}
        exec(compile(okww_overlay.source_text(), "ark_overrides.py", "exec"), ns)
        # 领日常、领战令的核对要翻真书页（test_okww 里另有测试）；这里只记它们什么时候被调
        ns["_claim_daily_checked"] = lambda task: self.ev.append("claim_daily")
        ns["_claim_battle_pass_checked"] = lambda task: self.ev.append("claim_battle_pass")
        self.ns = ns
        return ns

    def daily(self, *, target=SUPPORT[1], nest=True, used=0, ready=False, extra=None, nest_error=None):
        """一个新的 DailyTask 实例和它用到的各任务实例。"""
        c = self.classes
        self.ev.clear()
        self.tasks = {cls: cls() for cls in (c.TacetTask, c.ForgeryTask, c.SimulationTask, c.NightmareNestTask)}
        nest_task = self.tasks[c.NightmareNestTask]
        nest_task.error = nest_error
        # 只刷指定点位：给一个点位名，免得覆盖层去读机器上的配置文件
        nest_task.config = {"Only Farm These Nests": "梦枢天罗"}
        d = c.DailyTask()
        d.used, d.ready = used, ready
        d.support_tasks = SUPPORT
        d.config = {"Which to Farm": target, ADDITIONAL: ([NEST_ALL] if nest else []) + list(extra or [])}
        self.tasks[c.DailyTask] = d
        return d

    def order(self, *names):
        """事件流水里这几个事件第一次出现的位置。"""
        flat = [e if isinstance(e, str) else e[0] for e in self.ev]
        return [flat.index(n) if n in flat else -1 for n in names]


def _wire_nest_ok(w: _World, ns: dict):
    """聚落钩子要的指定点位过滤已装上；没装上时它会拒刷整轮（那是另一处的保护）。"""
    if "NightmareNestTask.find_nest" not in ns["_applied"]:
        ns["_applied"].append("NightmareNestTask.find_nest")


def _part_v3820_nest_before_stamina():
    w = _World("v3.8.20")
    ns = w.install()
    _wire_nest_ok(w, ns)
    for b in ("DailyTask.run", "DailyTask.open_daily", "DailyTask.run_additional_tasks", "NightmareNestTask.run"):
        check(f"{b} 已换上", b in ns["_applied"])
    c = w.classes
    for target, farm in ((SUPPORT[1], "farm_forgery"), (SUPPORT[2], "farm_simulation"), (SUPPORT[0], "farm_tacet")):
        print(f"\n[v3.8.20，勾了刷全部聚落，体力刷 {target}]")
        d = w.daily(target=target)
        d.run()
        nest_at, open_at, farm_at = w.order("nest", "open_daily", farm)
        check("聚落跑在读日常和刷体力之前", (0 <= nest_at < open_at < farm_at), True)
        check("一趟日常聚落只跑一次", w.ev.count("nest"), 1)
        check("附加任务只跑一次", w.ev.count("additional"), 1)
        check("上游刷体力后那次调聚落被跳过并记了一行", SKIP_LINE in w.tasks[c.NightmareNestTask].logs, True)
        check("领日常、邮件、战令照常", [e for e in w.ev if e in ("claim_daily", "claim_mail", "claim_battle_pass")],
              ["claim_daily", "claim_mail", "claim_battle_pass"])
        check("上游借来压住 ensure_main 的实例属性收回了",
              "ensure_main" in w.tasks[c.NightmareNestTask].__dict__, False)
        check("日常跑完：Daily Task Completed", "Daily Task Completed" in d.logs, True)
    print("\n[日常结束后单独跑聚落任务：照常跑，不被跳过]")
    nest_task = w.tasks[c.NightmareNestTask]
    w.ev.clear()
    nest_task.run()
    check("单独跑聚落：真进了上游", w.ev, ["nest"])


def _part_v3820_nest_error_and_disabled():
    w = _World("v3.8.20")
    ns = w.install()
    _wire_nest_ok(w, ns)
    c = w.classes
    print("[聚落出错：记错、留图、回主界面，刷体力和领奖照常，后面不再重刷]")
    d = w.daily(target=SUPPORT[1], nest_error=RuntimeError("传送超时"))
    d.run()
    check("聚落只进了一次", w.ev.count("nest"), 1)
    check("刷体力照常", "farm_forgery" in w.ev, True)
    check("聚落出错记进日常日志", any(m.startswith("聚落出错，不拖垮当趟日常") for m in d.logs), True)
    check("留了图", "nightmare_nest_error" in d.shots, True)
    check("回了主界面", ("ensure_main", "DailyTask") in w.ev[w.ev.index("nest"):], True)
    check("领日常、邮件、战令照常",
          [e for e in w.ev if e in ("claim_daily", "claim_mail", "claim_battle_pass")],
          ["claim_daily", "claim_mail", "claim_battle_pass"])
    check("日常跑完", "Daily Task Completed" in d.logs, True)
    print("\n[聚落里点了停止（TaskDisabledException）：整趟日常照常中断，不刷体力]")
    d = w.daily(target=SUPPORT[1], nest_error=w.Disabled("停了"))
    try:
        d.run()
        stopped = False
    except w.Disabled:
        stopped = True
    check("中断抛出来了", stopped, True)
    check("没刷体力、没读日常", ("farm_forgery" in w.ev, "open_daily" in w.ev), (False, False))
    w.ev.clear()
    w.tasks[c.NightmareNestTask].error = None
    w.tasks[c.NightmareNestTask].run()
    check("中断后单独跑聚落：真进了上游", w.ev, ["nest"])


def _part_v3820_untouched_paths():
    w = _World("v3.8.20")
    ns = w.install()
    _wire_nest_ok(w, ns)
    print("[没勾刷全部聚落：不提前跑，也没有跳过那一行]")
    d = w.daily(target=SUPPORT[1], nest=False)
    d.run()
    check("聚落没跑", ("nest" in w.ev, "nest_capture" in w.ev), (False, False))
    check("顺序：附加 → 读日常 → 刷体力 → 领日常", [e for e in w.ev if isinstance(e, str) and e != "login"][:4],
          ["additional", "open_daily", "farm_forgery", "claim_daily"])
    print("\n[只勾了「每日声骸用聚落」：上游在刷体力后用 run_capture_mode，位置不变]")
    d = w.daily(target=SUPPORT[1], nest=False)
    d.config["Farm Nightmare Nest for Daily Echo"] = True
    d.run()
    farm_at, capture_at = w.order("farm_forgery", "nest_capture")
    check("刷全部聚落没跑", "nest" in w.ev, False)
    check("每日声骸聚落在刷体力之后跑了一次", (0 <= farm_at < capture_at, w.ev.count("nest_capture")), (True, 1))
    print("\n[日常奖励已领满：上游不刷体力（覆盖层领日常时把剩的刷到空），聚落照样提前跑一次]")
    d = w.daily(target=SUPPORT[1], ready=True)
    d.run()
    nest_at, open_at = w.order("nest", "open_daily")
    check("聚落一次、在读日常前", (w.ev.count("nest"), 0 <= nest_at < open_at), (1, True))
    farm_at = [i for i, e in enumerate(w.ev) if e in FARMS]
    check("补刷的体力也在聚落之后", all(i > nest_at for i in farm_at), True)


def _part_v3714_no_double_run():
    w = _World("v3.7.14-beta.2")
    ns = w.install()
    _wire_nest_ok(w, ns)
    print("[v3.7.14：上游本来就在刷体力前跑聚落；提前那次跑过，上游那次跳过，不重复]")
    d = w.daily(target=SUPPORT[1])
    d.run()
    nest_at, farm_at = w.order("nest", "farm_forgery")
    check("聚落只跑一次", w.ev.count("nest"), 1)
    check("聚落在刷体力之前", 0 <= nest_at < farm_at, True)
    check("上游那次被跳过并记了一行", SKIP_LINE in w.tasks[w.classes.NightmareNestTask].logs, True)


if __name__ == "__main__":
    sys.exit(run_parts([_part_v3820_nest_before_stamina, _part_v3820_nest_error_and_disabled,
                        _part_v3820_untouched_paths, _part_v3714_no_double_run]))
