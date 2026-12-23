# ark-relay

The notification relay. Runs on the game machine as the Windows service
`ark-relay`; zero dependencies beyond the standard library (pywin32 for the
service wrapper, already installed there).

```
failure   push once, after the retries settle, with a one-line plain diagnosis
recovery  push "recovered this time, problem not solved" - self-healing != fine
success   silent, recorded
daytime   one interim summary per round, manual rounds included, no quota used
evening   the daily report after the last round; resent next day if it never went
countdown every summary carries the event's remaining time, from MAA's own cache
no boot   NOT this machine's job - GitHub Actions + Tailscale lastSeen
```

[docs/NOTIFICATIONS.md](../docs/NOTIFICATIONS.md) is the authority on all of the
above.

## Modules

Shared parts live in `ark_relay/core/`, feature modules live flat in `ark_relay/features/`.

| File | Responsibility |
|---|---|
| `app_main.py` | 交互会话应用宿主（`AppHost`）：开机阶段编排（`main`）、网络就绪等待与停止收尾（`SvcStop` / `SvcShutdown` / `stop-push`） |
| `automas_keeper.py` | 主循环唤醒、历史目录监听、跨零点恢复与历史日志补传、AUTO-MAS 后端保活与补丁维护（`automas_files/`） |
| `procwatch.py` | Win32 原生程序启动监听（`winproc` 快照差量）、掉线诊断与系统关机事件（1074 / 1075 `EvtSubscribe`）拦截 |
| `config.py` | 环境变量与路径配置读取、原子落盘工具、队列名归一 |
| `statestore.py` | 唯一状态档案（SQLite WAL 主库 + `state/state.json` 三方镜像防回滚，支持只读校验）、`relay.log` 大小轮转与跨卷读取、每日技术日志 `tech/<day>.md` |
| `ledger.py` | 运行账本（`State`，每行带 `outcome`：做完 / 没修好 / 被挡）、各游戏记录行转换、失败消息与日报正文拼装 |
| `causes.py` | 「一趟没成、为什么不算普通失败」的唯一原因表（维护、进不了游戏、理智不够、有人按停…）：关机、补跑、日报都查它 |
| `collector.py` | 扫描 AUTO-MAS 的 `history` 目录、汇总各游戏日志解析器与 HTTP 读取辅助 |
| `engine.py` | 核心轮次推进：记账、阶段播报、日报时点、自动关机与延迟更新衔接 |
| `mastercfg.py` | AUTO-MAS 配置契约核对（含 v5.8 YAML 读取）与 MaaEnd / MAA / OK-WW 母本安全读写 |
| `plan.py` | 直接读取 AUTO-MAS 排班与队列定义 |
| `notify.py` | 企业微信机器人与 Server酱通知发送、路由分流及短时网络截断重试 |
| `desktop.py` | 桌面会话截图、WinRT 本地 OCR 读屏与 Python 宿主程序查询 |
| `winproc.py` | Win32 原生 fail-closed 程序枚举、按名/PID 终止与 I/O 字节统计（基于 `psutil`，零 `tasklist`/`taskkill`/WMI COM） |
| `maafw_parser.py` | MaaFramework `maafw.log` 唯一结构化事件与真实 OCR 命中解析层（物理隔离 `param_.` 配置区、双目录与 `.bak`/`.gz`/`.tmp` 去重） |
| `skland.py` | 森空岛客户端与终末地角色练度读取 |
| `texts.py` | 全部群通知与日报固定文案、报错原因大白话翻译 |
| `watch.py` | 目录变更原生通知（Windows ctypes / macOS kqueue） |
| `wuwa_tables.py` | 鸣潮周本、凝素领域、无音区序号与名称掉落对照表 |
| `handle.py` | 运行结果记账、自愈核销、漏跑核对、未决故障告警与紧急停止补记 |
| `errwatch.py` | 中继自身 WARNING / ERROR 实时转群、已修故障复发标记、报警抄送落盘与上传 |
| `banners.py` | 三游戏卡池抓取公共框架、连续性与官方兜底核对 |
| `arknights.py` | 明日方舟卡池与官方通讯解析 |
| `endfield.py` | 终末地特许寻访卡池与公告解析 |
| `wuwa.py` | 鸣潮卡池、版本资讯海报读图与历史台账核对 |
| `echofarm.py` | 鸣潮 4C 声骸定时刷取与配置自动还原 |
| `essence.py` | 终末地基质刷取目标集齐后自动切刷垫子模式并入队好友微信提醒 |
| `evidence.py` | 运行故障证据包打包与腾讯云 COS 直传（零第三方临时图床）及每日完整日志备份上传 |
| `task_shots.py` | 终末地每个子任务结束时的桌面截图留档 |
| `gameupdate.py` | 队列后游戏客户端更新调度与终末地母本开关核对 |
| `efstart.py` | 终末地启动器辅助拉起与 AUTO-MAS 启动方式对齐 |
| `maaend_launch.py` | 终末地 1280×720 窗口启动与收工恢复全屏设置核对 |
| `trigger.py` | 识别脚本触发来源（排班队列、中继补跑、人工手动运行） |
| `maintenance.py` | 三游戏官方停服维护公告与终末地开服状态读取 |
| `makeup.py` | 明日方舟与终末地失败后的自动补跑及当天标记 |
| `masterhold.py` | 终末地母本临时占用的唯一所有者（补跑、基质刷垫子补刷）：占用、谁占着、改回、改不回时报警 |
| `activity.py` | 鸣潮每日活跃度不足 100 时的晚班补齐与告警 |
| `ak_activity.py` | 明日方舟新开与复刻活动检测（官网活动公告 + MAA `StageActivityV2.json`）、状态去重与群/好友双路提醒 |
| `chip_guard.py` | 明日方舟森空岛芯片库存巡检（普通芯片≥10、等效双芯片≥8），缺口当日开本时第一优先级切芯片关并按需吃理智药 |
| `friend_events.py` | 好友微信 4 类严格白名单事件源（次日新卡池、5 天内月卡、明日方舟开活动、终末地基质切刷垫子）、幂等队列与双硬锁门禁 |
| `collect_retry.py` | 终末地自动采集失败路线单独补跑（最多两轮） |
| `modes.py` | 调试模式与「下次跑完不关机」开关读写 |
| `busy.py` | 机器忙不忙的唯一判定（在跑 / 游戏开着 / 留机），带机器端命令行 `launch.py busy`，所有关机守卫和远程工具都只问它 |
| `daygoals.py` | 当天业务目标：今天到点的队列、在做的补跑 / 刷声骸 / 补刷 / 更新还剩什么没了结；现在只影子运行，和关机判定不一致记一行日志 |
| `hardlock.py` | 硬锁（11-26 用户令）：锁着不派发、不补跑、不收信箱指令（调试模式除外）、不自更新；定时开机按设计关机；只有两步合格的解锁记录才解除 |
| `needtable.py` | App 库存页最新六星满练需求表重算与上传 |
| `okww_overlay.py` | 鸣潮 `ok_tasks/` 单文件原子组装补丁（源自 `okww_files/parts/`）与上游结构契约＋参数签名探针核对 |
| `phone.py` | 手机遥控总入口，自带离线待办 `Inbox`，委托 `phone_parts/`（`wire`：信封、COS、额度、指令序账本与心跳 / `channel`：信箱、指令编排、月卡与 AUTO-MAS 中文标注）完成 COS 优先命中即止收件、COS `cmd/*` 离线补收与跨重启指令序防覆盖、ntfy 长连接与月卡提醒 |
| `resources.py` | 手机页森空岛会话与当日运行次数统计 |
| `commands.py` | 远端命令白名单、参数校验与结构化回滚保护 |
| `redbutton.py` | 紧急停止按钮（estop）执行与 AUTO-MAS 接口调用封装 |
| `snapshot.py` | 手机端展示用的全量脚本与队列配置快照 |
| `preupdate.py` | 开机窗口预更新总控、AUTO-MAS 自更新与鸣潮 OK-WW 脚本更新及依赖补齐 |
| `report.py` | 每日战报汇总发送与各代码版本战绩计分板 |
| `runwatch.py` | 在跑任务超时巡查与整条队列超时告警（含状态库故障防刷屏保护） |
| `maa_start_watchdog.py` | 明日方舟开游戏卡死 5 分钟看门狗 |
| `maaend_watchdog.py` | 终末地双目录框架日志监听、截图驱动与插件崩溃/停更 10 分钟看门狗 |
| `queues.py` | 队列开关改写与终末地失败重试次数固定守护 |
| `stagegate.py` | 明日方舟关卡导航可达性预检门 |
| `selfcheck.py` | 开机 12 项自检、早晚班收工体检、运行输入留档与发版前误报回放闸 |
| `selfupdate.py` | 按 `relay/manifest.json` 比对哈希自更新代码；清单 `requires` 记的运行环境本机没有就不更新，等 Mac 整套部署 |
| `selfupdate_idle.py` | 在线空闲自更新：机器从忙变闲那一下问 COS 有没有新版、有就换上重启；换版前记原因，新版起不来 `packaging/launch.py` 自动退回；同一次开机再起来赶上在忙，动 AUTO-MAS 的开机步骤挪到闲下来做 |
| `shutdown.py` | 早晚班收工自动关机显式有限状态机（`ShutdownFSM` / `ShutdownExecutionFSM`）与系统事件 1075 取消关机群报 |
| `collector_maa.py` | 明日方舟 MAA 运行日志与掉落解析 |
| `collector_maaend.py` | 终末地 MaaEnd 历史日志与框架日志任务轨迹解析 |
| `outcome.py` | 运行结果逐项核对、鸣潮中英文日志归一与游戏日志未知报错拦截 |
| `annihilation.py` | 明日方舟剿灭与鸣潮周常乐园每周一次开关门 |
| `weeklyboss.py` | 鸣潮周本每周一次计数与波片预留开关 |
| `sanity_plan.py` | 明日方舟理智刷取计划写入 |

模块表和实际文件由 `tests/test_evidence.py` 盯着，加文件不登记会红。

## Running it

```bash
python -m ark_relay check      # self-test
python -m ark_relay test       # send one test message
python -m ark_relay local      # foreground; production runs app_main.py (scheduled task \ArkRelay\main)
```

Configuration is environment variables or `relay/.env`; the list is in
[docs/CONFIG.md](../docs/CONFIG.md).

## Why there is no server

Server mode was retired on 2026-08-20. Every capability a cloud server had now
has an implementation that needs no server *and* no upload code on the machine -
which matters, because the machine cannot reach github.com or api.github.com at
the TCP layer at all.

| Old server feature | Replacement |
|---|---|
| boot / shutdown supervision | GitHub Actions reads Tailscale `lastSeen`. tailscaled connecting at boot and dropping at shutdown is a signal the machine already sends |
| heartbeat timeout alarm | none - by the 2026-08-18 decision there is no periodic heartbeat, only those two events plus scheduled checks |
| command queue from the phone | COS 离线指令桶（`cmd/*` 持久化防丢）+ 仓库 `queue/config.json` 经 COS 优先命中即止收件，辅以 ntfy 实时通道 |
| collect, judge, push | local mode already did this |
| status web page | reports and alarms go to WeChat; the rest is the GitHub web UI |

## The four gates on commands

A model may only emit an **action name from this table**. It may never emit a
JSON patch.

| Action | Reversible | Needs confirmation |
|---|---|---|
| `run_now` | - | **会真的开跑一趟**：调 `/api/dispatch/start` 派发那条队列。手动派发的唯一正门是 `scripts/mac/run-one.sh`（内含忙闲闸门），不要裸调 dispatch |
| `skip_today` | yes | no - disables that queue for the day and restores it afterwards. Takes `"day":"YYYY-MM-DD"`; the inbox is only read at boot, so a stale one is refused rather than skipping the wrong day |
| `unskip_today` | yes | no - cancels today's `skip_today` for that queue: drops the flag, or re-enables the queue at once if the skip already engaged (the phone's queue switch turned back on, 2026-09-15) |
| `debug_mode` | yes, self-expiring | no - `days:N` or `off:true`; while active: no shutdown, no missed-run alarms |
| `alarm_hold` | yes, self-expiring | no - `on:true` (`reason`, optional `alert_ts`, `internal:true`) or `off:true` (optional `expected_at`, `expected_created_at`); holds shutdown until 10 minutes before the next scheduled power-on while an unfixed fault alarm is open |
| `set_stage` | no, writes config | **yes** |
| `set_medicine` | no, writes config | **yes** |
| `set_wait_time` | no, writes config | **yes** - 60-600 only, see [CONFIG.md](../docs/CONFIG.md) |
| `tacet_shots` | yes | no - 日报后面要不要带无音区结算截图（`on:true/false`，默认不带；手机页那个按钮） |
| `monthcard` | yes | no - 登记月卡（`game` 为 明日方舟 / 终末地 / 鸣潮，再填 `add:N` 充值了几次或 `left:X` 游戏里还剩几天，二选一；手机带来的 `last` 最后领取日与 `at` 登记时间照用，比已存登记旧的不改）；最后领取日前 5 天起每天一条 Server酱 |
| `skip_shutdown` | yes | no - arms the one-shot 「下次跑完不关机」 mark (no expiry; `off:true` pulls back a mark not yet spent). It is spent when the next 早班/晚班 run finishes: that shutdown occasion is skipped, the re-checks after it do not power off, and the machine stays on until the run after that, which shuts down as usual. Once spent there is nothing to cancel. Pressed inside the relay's own 60-second countdown it cancels that countdown instead. The desktop `中继关机开关.bat` and the phone switch both send it (see `modes.skip_armed`) |
| `weekly_boss` | yes | no - 鸣潮周本「打第几个」。次数（3）和难度（90 级）是游戏规则，钉死在中继里不给改 |
| `weekly_boss_plan` | yes | no - 鸣潮周本跨周轮换计划（`steps` 按周次指定目标序号或秘境名，`return_to` 跑完后切回目标；`clear:true` 清空计划） |
| `echo_farm` | yes | yes - 鸣潮：盯着 F2「讨伐强敌」里的第几个 boss 刷 4C 声骸，**刷到指定时刻为止**（`until` 写 `08:30` 这种，按机器的钟）。开跑前把 FarmEchoTask 的原配置整份存下来，收工时还原——那份配置和每日的周本共用 |
| `echo_farm_stop` | yes | no - 提前收工：停掉刷取并把配置还原 |
| `echo_farm_until` | yes | no - 改正在刷的那趟的收工时刻，提前或延后都行（`until` 写 `21:00` 这种）。只动收工时刻，存下来的原配置、开跑时刻和重开次数都不动 |
| `set_config` | no, writes config | **yes** - 改 MAS 侧用户配置，**只改已存在的字段**，凭空造的会被拒 |
| `set_master` | no, writes config | **yes** - 改脚本自己的母本配置（MaaEnd / OK-WW / MAA）。这两个脚本的快速配置是关的，MAS 侧改了不生效，所以手机页那两段走的是这条 |

`sanity_plan` and `queue` are handled in `phone.py` before the
whitelist, as all-or-nothing batches, because their fields depend on each other.

The confirmation gate exists for the model path. Commands arriving through the
inbox are confirmed by the act of editing the repo file, so `phone.py` supplies
`confirmed: True` itself.

Applying any of them: back up → write → `json.loads` → structural diff → **roll
back unless added=0, removed=0 and changed matches expectation**. That gate has
caught one real incident already; see [OPERATIONS.md](../docs/OPERATIONS.md), "Changing game configuration".

## The timezone contract

Three clocks are in play: server UTC+8, operator UTC+9, and whatever host the
code runs on.

1. **All judgement uses the server clock.** `SERVER_TZ` is a hardcoded UTC+8
   fixed offset and deliberately does **not** read the host's local timezone.
   09:00 and 21:30 are aligned to the smart plug, the BIOS wake and AUTO-MAS's
   timers, all of which run on that clock. So where the relay is deployed cannot
   change a verdict.
2. **Everything persisted is ISO 8601 with an offset** - `2026-08-14T09:00:12+08:00`,
   never a bare `09:00:12`. An absolute instant reads the same on any machine.
3. **Everything shown to a human names both clocks.** `both_clocks()` prints
   `09:00（东京 10:00）`.
4. **No bare `datetime.now()` anywhere.** Every call carries `tz=SERVER_TZ`.

Rule 4 is not fastidiousness - see [OPERATIONS.md](../docs/OPERATIONS.md), "Schedule".

## No model in the loop

The relay calls no language model. Whether a run failed, which task failed, the
stage, the drops, the sanity numbers, whether something is overdue - all of it is
decided by ordinary Python in `ledger.py`, and the alert and the daily report carry
exactly that. The model-written daily report went 2026-10-13; the failure alert's
model diagnosis and `ARK_LLM_*` went 2026-12-01 (the user: no model calls).

## Verified against real records

```
MAA     ok=True   45 min   龙门币 x28800 · 技巧概要·卷2 x4 · 家具零件 x6
MaaEnd  ok=False  43 min   failed: protocol space, daily reward collection
idempotence: a repeat scan yields 0 records
whitelist:   'rm -rf /' refused / unconfirmed set_stage refused / bad stage code refused
```
