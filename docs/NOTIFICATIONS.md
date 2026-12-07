# Notification model (authoritative)

Dictated by the operator on 2026-08-20 and read back for confirmation on the
spot. **This page defines the required behaviour.** Where code or any other
document disagrees, this page wins and the code is a bug.

## Three kinds of summary

| # | Name | When | Title |
|---|---|---|---|
| 1 | **Daily report** | after the evening queue finishes, once a day | `📋 08-20 · 全绿 ✅` |
| 2 | **Interim look** | after a daytime queue finishes | `🔎 08-20 · …（临时查看）` |
| 3 | **Manual run** | after a hand-triggered queue finishes | `🔎 08-20 · …（手动执行）` |
| 3b | **Weekly gate** | when one of the once-a-week items the relay books reaches its weekly cap (OK-WW 周常乐园, OK-WW 周本; MAA 剿灭 is AUTO-MAS's own record since the 2026-10-11 hand-over and gets no `🗓️ 周常` line) | `🗓️ 周常` — one line, same shape: `鸣潮 · 周常乐园：本周已完成，暂停检查到下周一` / `鸣潮 · 周本：本周三次已领满，暂停到下周一`. Monday boot sends ONE `🗓️ 新的一周` with all three status lines (剿灭's read from AUTO-MAS: `明日方舟 · 剿灭：本周已打满，暂停到下周一`). Operator 2026-09-07: the three must share page logic, judgement and notifications. |
| 3a | **Tacet-field drops** | right after 1/2/3, when OK-WW farmed a Tacet Suppression that day | `🖼️ 无音区产出` — one text line (configured index, zone name, echo sets) then ONE image: the final results page (six drop slots). Group robot only (image messages); each screenshot sent once (`state/tacet-shots-<day>.sent`). Operator 2026-09-07: only the drops page, nothing else. |

They do not consume or cancel each other:

- An interim look or a manual run never uses up the day's daily report. The
  evening report still goes out (`send_daily_now(mark=False)`).
- However many daytime rounds run, that many interim messages go out - one per
  round, not one per day.
- A hand-triggered catch-up round sends its own message, explicitly labelled as
  manual.

### What the daily report leaves out: the technical log (D-1010)

The user, 2026-10-10 22:47 Osaka (quoted in BOARD/DECISIONS.md D-1010): the daily
report is for a person. It says which game ran, what it farmed, what did not
go through, the make-up outcome, the event countdown, the banners and the
Endfield list. Everything technical goes to the technical log instead,
`<state>/../tech/<day>.md` (`C:\ProgramData\ark-relay\tech\` on the machine,
`core/statestore.py`), appended by `report.write_daily_techlog` where the day's
report is sent and marked (never by an interim look): the deploy notes
(「今天中继改了什么」; the report keeps 「今天中继更新了 N 次」), the relay's own
faults, the machine checks, the boot self-check, the test-window count, and each
row's evidence link, MaaEnd version and OK-WW client file names, and a finished
MaaEnd run that did not exit by itself (the relay closed it; it no longer keeps
the title off 全绿). Rows name the game (明日方舟 / 鸣潮 / 终末地), not the script, and
no tool name (MAA / MaaEnd / OK-WW / AUTO-MAS) is left anywhere in the title or the
body (`ledger.plain_words`; the tools' own sentences said plainly). Failed
runs of one game in one shift with nothing to show are one line with the shift,
why and whether it was made up later (「❌ 明日方舟 早班 09:00–09:04（东京 …）连试 3 次
没跑成（关卡 YW-4 当时走不到），12:15 手动补跑成功」), one title item
(「明日方舟早班没跑成（12:15 补上了）」). Durations stay, and so do the retry words
(「后来在 HH:MM 那趟重试里做成了」, 「有项目重试后成功」): both are results he reads
(验收 2026-10-11). `relay/tests/test_alarm.py`.

Kind 2 exists only while the system is under test: set `ARK_INTERIM_REPORT=0`
to stop it once the daily report alone is trusted. Turning it off must not
affect kind 1, which is why it is its own switch - `ARK_REPORT_BEFORE_SHUTDOWN`
governs a different thing, the backstop that fires from inside the shutdown path
when the interim never got delivered.

Kind 2 is not sent on a timer: the morning round powers off seconds after
finishing, so a timer would have to fire inside a moving window between
"finished" and "off". Reporting when the round completes is deterministic.

## Every summary must carry

- Stage, drops, sanity, start and end times - **both clocks**, server and Tokyo.
- **Time remaining on the current event, with a countdown**, read from MAA's own
  `cache/gui/StageActivityV2.json`.
  - under 36 hours: prefix ⚠️
  - event already over while the stage is still the event stage: say plainly
    that the next round will fail and the stage must be changed now
- Tomorrow's plan: what will run, which stage, how sanity will be spent.

## Immediate notifications (not summaries, not bound by the rules above)

| Event | Behaviour |
|---|---|
| Task failed | push once, after all retries have finished, with a plain-language diagnosis |
| Recovered on retry | **daily report only**, not pushed: the failed run's row says the retry or the make-up got it, the make-up line says 「<游戏><班>失败后自动补跑…，走通了」 (the table 「Recovered by itself」 below; why each case is not a fault, with the code that checks the later success: USER-SWITCHES.txt). What the user wants, 2026-10-06 05:07: 「报错后自己好了的，只进日报、不进群。本来不就这样吗？本来不就是他自己弄好的，自己能修好的东西，不进报错里吗？」 |
| Task succeeded | **silent**, recorded only |
| Should have run and did not / something missing | alarm immediately |
| Config command applied | **not pushed** (route `log`, 「📱 配置已修改」): the receipt - inbox version, name, note, what changed in plain language - is written to relay.log and shown on the remote App; a command that failed is pushed (「📱 配置没改成」). The same for our own `order.sh` orders through the repo inbox: 「⚙️ 配置已更新」 is log only, a batch with a ✗ line is 「📱 配置没改成」 |
| **Relay code updated** | **not pushed** (route `log`, 「🔄 中继已更新」): written the moment the new code is actually running - version before and after, and which files changed - into relay.log and the technical log's 「今天中继改了什么」; the daily report says 「今天中继更新了 N 次」 |
| **Relay code update failed** | push why, which files did not land, and that the machine is still on the old version |
| A notification channel is broken | alarm over whatever channel still works, **every send it refused** (the user, 2026-10-06: 「不论多少次什么错误都要发」). |
| MaaEnd updated itself | **not pushed** - the beta channel ships most days, so a notice per update is a daily message with nothing to act on. Log only |

## Updates must land at boot, and must record themselves

Two rules, both given by the operator on 2026-08-21.

**At boot, never at the end of a queue.** The machine powers on at 21:20 and
the queue starts at 21:30; the relay is up a minute or two after boot, so
roughly eight of those ten minutes are usable and they exist for exactly this.
The morning gap is the same shape: power at 08:45, queue at 09:00. An update
applied after the run would sit unused until the next boot, and a command that
needs it could not be understood in the meantime. `service.py` runs selfupdate
at service start, before the inbox, and restarts itself immediately so the new
code is live before the queue fires.

**Record the moment it takes effect** - code updates as well as config ones.
Neither is pushed any more (both titles are on the `log` list, see the routing
table below); what follows is about when and by which process the record is
written, which still holds.
The process that applies a code update is still running the old code and is
about to replace itself, so it cannot be the one to report. It records what it
did, and the process that comes up on the new code writes the record (the
log-only 「🔄 中继已更新」 send). That way the record means "the new code is
running", not "the files were written".

The first update after this shipped is a special case: the code that applies it
predates the feature and leaves no record. So the record is also derivable from
the applied version alone, compared against the last version announced.

**A failed update is announced as loudly as a successful one.** An update that
was available and did not land leaves the machine running old code while
everything upstream assumes the push took effect - the same trap as an scp that
returns 0 without transferring, and the reason `deploy-relay.sh` verifies
hashes. The notice says why it failed, which files did not land, and that the
machine is still on the previous version. It repeats on every boot until an
update succeeds, because the machine boots twice a day and an unfixed channel
should keep saying so.

## Shutdown

- The relay powers the machine off after the queue has finished **and** the
  report has been delivered. This is the design and it stays.
- **Nothing else powers the machine down without an explicit instruction.**
  The relay's own post-run shutdown is the only automatic one.

## Only the relay pushes. Nothing else. Ever.

This is the design, stated by the operator and predating everything else on
this page: **MAA and AUTO-MAS never notify anyone directly.** They produce run
records; the relay reads those records, decides what is worth saying, and says
it. That is the whole reason the relay exists.

So every push switch in every profile of every downstream program is off, and
stays off. There is no "but this one goes to the other person" exception - the
other person is inside this system too, and a direct push from MAA bypasses all
of it: the retry logic that suppresses a first failure, the daily grouping, the
countdown, the one-channel-is-enough delivery rule.

When a config looks like it might be someone else's business,
ask what the system was supposed to do - do not infer the intent from the
config, which is exactly the artefact that may be wrong.

The packaged relay's watchdog (packaging/watchdog/ark_watchdog.py) is part of the
relay, and it pushes only what the relay cannot say because the relay itself is not
running: four group rows in the table below (🔌 中继停了 / 🔌 中继反复崩溃重开 /
🔌 游戏机开着，没人登录 / 🔌 看门服务没能正常检查), each at most once until the relay is back (the crash loop: once an
hour; the watchdog's own failed looks: once until a look ends cleanly). It sends straight to the group bot (WECOM_BOT_URL
in the relay's .env): it is a separate small program and cannot use the relay's
notifier. Its copy passes texts.plain() (relay/tests/test_host.py). A
restart that worked is written to watchdog.log only.
At a Windows shutdown it also sends the relay's last 「停止前」 state to the remote App when
the relay could not (`launch.py stop-push`, docs/OPERATIONS.md): a state, not a notification,
so it has no row below.

## Channels

| Channel | State |
|---|---|
| Server酱 (`sctapi.ftqq.com`) | the daily report and every other notice that is not an alarm; the group's fallback (see 「Three channels, three jobs」) |
| WeCom self-built app | **down**: `errcode=60020`, the home IP is not in the trusted list |
| WeCom group bot (`WECOM_BOT_URL`) | carries the real alarms; configured on the machine (since 2026-08-30) and, since 2026-09-23, in the Mac's push.env too; has no trusted-IP list, so it survives a changing home IP |

MAA's and AUTO-MAS's own direct pushes are all off - both would reach the same
WeChat, so leaving them on delivers everything twice. When WeCom comes back,
expect duplicates until one channel is muted.

Server酱 has two product lines with different key prefixes - `SCT...` is Turbo,
`sctp...` is Server酱³ - and `notify.py` handles both, sending everything to
`sctapi.ftqq.com` (the per-uid `{uid}.push.ft07.com` host that Server酱³
documents returns 403 for this key and is not a usable fallback). Which line
this deployment's key belongs to is not recorded here; the key lives in
`relay/.env` on the machine and in `~/.config/ark/push.env` on the Mac.

Delivery rule: **one channel delivering counts as delivered.**

Every delivered send leaves one INFO line in relay.log naming its route and the
channel that took it, 「推送已送到：<group|daily|info> 路，<channel> 收下 ｜ <title>」
(`notify._say_delivered`), so a fallback - a daily report taken by the group
robot, an alarm taken by Server酱 - leaves a trace of where it went.

### Three channels, three jobs (2026-09-14 evening)

| Channel | Carries | Code |
|---|---|---|
| WeCom group robot | real alarms someone has to act on | `send(..., alert=True)` |
| Server酱 | the daily report (and its 补发 / 临时查看) and every other notification that means something | `send(..., daily=True)` / `send(...)` |
| WeCom self-built app (private chat) | nothing on its own - only text the operator dictated (`push.py --private`) | never in an automatic order |
| WeCom group robot, **总统令** (the one exception, BOARD A45 (3), 2026-09-23) | 「总统令第 N 条：…」 - the operator's ruling on a question the sessions still disagree on after a meeting. Sent by hand from the Mac, group robot only, no fallback; N is checked against `~/.config/ark/decrees.jsonl` so none is skipped or repeated | `scripts/mac/push.py --decree N "…"`; `--decree --check` probes the key without posting |

The operator, 2026-09-14: 「群里面的机器人通知，只允许出现正常的日报、以及日报中的
真实报错报警通知」「server酱里允许一切有意义的通知」「私聊的通道只允许是我本人亲自口述
允许让你去发某些内容」「三个不同的通知各司其职，不要混在一起，而且根本目的是不要去
打扰我」. The group falls back to Server酱 when the robot refuses (an alarm must
arrive); the daily report falls back to the group (in 2048-byte pieces) when
Server酱 refuses; other information Server酱 refuses is returned as undelivered
and never escalated into the group or the private chat.

The daily report moved from the group robot to Server酱 the same night (the
operator: 「企业群机器人的文字上限有，日报改成server酱推送」): a group text
message is capped at 2048 bytes, so the report arrived as three or four
「(1/4)」 pieces; Server酱 renders it as one Markdown message.

### Guarantee (2026-09-14)

The user, after being pushed to more than ten times in one day: 「根本目的是不要去打扰我」
「在你整顿好之前，我是不会开的」. What is promised, and what enforces it:

1. **The group robot carries real alarms, nothing else.** A title reaches the
   group only through `alert=True` (or as the daily report's fallback when
   Server酱 refuses); since 2026-10-06 every failure is one of them, and
   `route_of` demotes no failure-shaped title. What the relay or AUTO-MAS recovered from by itself is
   not sent at all; the daily report says it (the user, 2026-10-06 05:07; the
   table 「Recovered by itself」 below). The daily report itself goes to Server酱 (`daily=True`).
2. **Nothing already in the daily report or on the remote App is pushed.** Such
   titles are on the `log` list in `notify.py`; adding a push means adding a
   row to the table above with a reason, and the test fails otherwise.
3. **The private chat is never written to on my own initiative.** It is in no
   automatic order; `push.py --private` exists only for text he dictates.
4. **My tests never reach him.** Test dispatches are marked (`run-one.sh --test`)
   and collapse to one line in the daily report; the drill scripts that emit
   a push say so in their header and are run only when he asked for a test.
   A failure or a relay error during a test run still goes to the group like
   any other (2026-10-06: every error, every time); only the daily rows collapse.
5. **A new notification is a change to this file first.** No `notifier.send`
   call site is added without a row in the table and a test line.

If a push reaches him that breaks one of these, the fix is a route change here
and a test, not an explanation.

### Every title and where it goes (`notify.route_of`; `relay/tests/test_alarm.py` checks this table against the code)

What the daily report or the remote App already says is **not pushed at all**
(route `log`): it is written to relay.log and counts as delivered. Expected
volume on a normal day: one daily report and zero to two other messages on
Server酱, zero alarms in the group.

| Title | Route | Why |
|---|---|---|
| 📋 日报 / 🔎 临时查看 / （补发） | daily | the one message of the day; Server酱, the group robot only when Server酱 refuses |
| ❌ <script> 失败 | group | an OK-WW run failed and stayed failed (MAA / MaaEnd: see the next row), every time - the same step again included. Also, with no make-up: a run a person started at AUTO-MAS itself (`trigger.py`; first line 「这一趟是有人在 AUTO-MAS 上手动开的，不是定时开的。」), whose failed attempts fold like a shift's since 2026-10-16 (`handle._hold_hand_started`: held until the same AUTO-MAS task's later attempts decide, a later success of that task heals them - daily report only - and only the task's last failure is pushed, once the script has stopped; until then each attempt was pushed at once), and a MAA failure on a day with a registered Arknights update, pushed at once (first line 「今天登记了明日方舟的版本更新。」) |
| ❌ <游戏><班>没跑成 | group | a MAA / MaaEnd failure AUTO-MAS's retries did not get past, once its one make-up run (`makeup.py`) is over and did not go through - or it got none (the day's one is spent, MAA had already fought, past midnight). Pushed at once (user 2026-10-05 15:38: 「为啥群里不响？你们不是没处理好吗？」), with the make-up's outcome, where it failed and the evidence link. Every such failure (the user, 2026-10-06: 「不论多少次什么错误都要发」); the key is the record (`handle.py`, 「未解决|<run_id>」), so only the same record handled twice is not pushed twice. Shift (in the text) from AUTO-MAS QueueConfig, else before 12:00 = 早班. Could not enter the game and MAA short of sanity have rows of their own (group since 2026-10-06); a make-up that went through is not pushed (「Recovered by itself」 below); a failure cut short by his own red button (停一切) is pushed at once, saying so (`handle._handle`, since 2026-10-06) |
| ⚠️ 明日方舟理智不够，这一趟没打 | group | MAA read less sanity than the stage costs and fought nothing (`outcome.maa_sanity_short`), and AUTO-MAS booked the run as failed; both numbers in the text, key 「理智|<run_id>」. Not held, no make-up. |
| ⚠️ <游戏><班>没干完 | group | a MAA / MaaEnd round exited normally with items undone (no make-up is run for it), every such round, whichever items - 自动采集 / 应急理智加强剂 alone included |
| ⚠️ <游戏><班>没按你的设置跑 | group | a MaaEnd round did its work, but by the defaults: a new version reset saved options (outcome.summarize SETTINGS checks, nothing else undone). Same path as 没干完 (`handle._push_undone`, no make-up); said apart since 2026-10-12, when six reset 自动囤货 buy lists went out as 「有 1 项没干成」. |
| 🔁 鸣潮早班活跃没满，晚班补 | group (notice) | not a fault: an OK-WW round's daily activity stopped under 100 after its waveplates (backup included) ran out, and a queue is still to come today. `activity.morning` passes that item as 「晚班补」, books a top-up for the next queue time and says so once (`send_group`, no alarm, no ledger); after that queue the relay dispatches OK-WW once and the round is judged as usual, so short of 100 again is 「⚠️ 这一轮没干完」; a top-up that never got to run (not dispatched after 3 tries, no record 2 h after its dispatch, or still booked the next day) is one 「⚠️ 这一轮没干完」 too (`activity._alarm`). The user, 2026-10-23: 「中继不报警但是要在群里说一声今天早班没满活跃，晚班补。如果连晚班都没满就报警。」 |
| ⚠️ 这一轮没干完 | group | an OK-WW round ended with items undone; also a run a person started at AUTO-MAS itself that ended with items undone (first line 「这一趟是有人在 AUTO-MAS 上手动开的…」). Items include the daily activity chests (any chest up to the points not showing the claimed tick after two tries: 「每日活跃奖励领到了」, since 2026-10-10), the battle pass (「战令（先约电台）点了领取」: the page did not open on the overlay's second try in the same run, or upstream's 「can not battle pass」 is in the log, since 2026-10-11 - a day's podcast points not claimed that day are lost, and upstream's claim logs one ERROR and carries on to 「Daily Task Completed」 with no retry, so a miss read as a clean run), the weekly boss short on waveplates (「周本（结晶波片不足，奖励没领）」, since 2026-10-11; 10-07..10-11 daily report only on a verdict that rested on the user's words - why it is pushed: USER-SWITCHES.txt at ark_overrides.py:_skip_short) and daily activity under 100 (「每日活跃满 100」: 「今天活跃 N 分，没满 100」, only the score - the user, 2026-10-10 19:55, relayed by 网页-验收: 「不用写差哪几项，写多少分，未满一百报警就行。」) |
| ⚠️ 基质刷取没能切成刷垫子 | group | a MaaEnd record showed essence target mode ending with 「勾选武器的基质均已满足，结束任务」 and `essence.step` could not switch 基质刷取 to filler mode (AutoEssenceMenu Random, 使用刻写券 off, every region) in the master: a definition missing, the master missing, or the write / whole-file read-back failed (the `.bak-essence-filler-*` backup beside the master is the original). Once per such record, not retried. The switch itself is one line on that run's daily-report row (`texts.essence_filler_on`), never pushed to the group, and enqueues `endfield_essence_filler` to the strict 4-category friend-notify event channel (`friend_events.py`, owner 2026-11-27 10:47 Tokyo: send to friend, not group) |
| ⚠️ 终末地设置没能自动改回 | group | the make-up (`makeup.py`) switched 存放背包 on and moved it in front for a full bag (or a make-up before 2026-10-06 narrowed the MaaEnd master), and neither its saved flags nor its full backup can be read back; pushed once, and no make-up touches the master again until a person deletes `state/makeup/narrow.json` |
| ⚠️ 终末地应急理智加强剂：中继确认不了还能不能用上 | group | at every boot (`boot_stages._stage_reenable_maaend`, `gameupdate.spmed_check`): MaaEnd's booster confirm step (`AutoUseSpMedicationQuickUse`, from v2.30/v2.32 `__AutoUseSpMedicationUseEmergencySpBooster`, in resource/pipeline/nodes.json) is not in a shape known to work - fixed means every all_of element is a node name or an inline recognition inside its own recognition block; from MaaEnd v2.33.0-rc.1 (upstream PR #6476) the v2.32 node is also known-good as "ocr": action Click on a top-level OCR recognition with non-empty expected texts and a four-number roi; it rings for the 09-03 broken shape, a shape the relay does not know, the step under neither name, or nodes.json unreadable. Not deduplicated: every boot that sees it rings again. The task stays on; the relay never switches it off (user 2026-10-06: 「那个要一直开着，如果上游maaend改了导致没生效就要报警 ... 我开的任务是谁说要关的」) |
| <队列> 没有运行 / 机器没开机 | group | the machine or a queue did not run. Also 🔌 <script> 没有运行（<班>）, pushed the moment the relay reads AUTO-MAS refusing that script at its config check (app.log 「<type> 调度器 | 未通过配置检查: …」 after 「业务调度 | 任务开始: <script uid>」, no history record; `runwatch.check_config_skips`, since 2026-10-16), with AUTO-MAS's reason in plain words (`texts.config_skip_why`); the skip is booked as that shift's failed run, and its key is the missing-item check's own (漏跑|<day>/<queue>/<HH:MM>/<kind>), so neither that check nor the overdue check says it again |
| 🔌 AUTO-MAS 启动不起来 | group | nothing can run until a person looks |
| ⚠️ 中继自更新没成功 | group | the relay is stuck on old code |
| ⚠️ 中继暂时不能在脚本跑完时马上处理结果 | group | results would be delayed |
| 🩺 中继自己报错了 / 🩺 中继自己报错了（v<N> 修过的又出现了） | group | every WARNING and ERROR line the relay logs, each time, at once (`errwatch.py`). The user, 2026-10-06: 「只要是报错，就说这个中继程序它出现问题了，立马就向群内机器人报告错误。不论多少次什么错误都要发 ... 你正常情况应该一条都不发的。」 A kind already recorded as fixed in v<N> goes under the second title. Sent to the group robot alone (`send_group`) and never dropped: what it refuses stays queued on disk (state/errwatch-queue.json) and is sent again (30 s, then up to every 10 minutes); a line the robot has refused for 10 minutes goes the usual alarm way (robot, then Server酱) and stays queued if that fails too; once the queue has backed up, waiting lines go out merged as 「…（N 条）」, identical ones as one line with their count. At most one push every 3 seconds from here (the robot takes 20 a minute). A line that only repeats an alarm already delivered to the group (e.g. 「已告警」, 「已进群」) is not pushed again; a line logged while pushing is not pushed (no loop). Not suppressed while the machine goes down. The technical log's section 「中继自己记下的报错」 (written with the day's report, not in it) lists the day's lines with 已报群 / 还在排队. |
| 🔬 上机核对没过：<编号> <内容> | group | a change never confirmed on the machine was checked by the machine itself after the run or trigger that exercises it (`machinecheck.py`, checks in `machinechecks.py`) and did not hold; every time it is judged (the user, 2026-10-06 04:59 / 「只要是报错…都要发」). A #28 FAIL whose tasks are all on a 「没证据」 alarm that booking sent goes out inside that alarm, which carries the same verdict and MaaEnd's reason, and is not sent a second time (`machinecheck.Result.pushed_with`, `machinechecks._fail_28`); the same alarm sent earlier that day for another run does not count, so a second abort is pushed by #28. A #28 FAIL about a run held for its retry (booked ok=False, as MaaEnd stopping itself is) waits until the hold is over: inside the retry's 「没证据」 alarm when that alarm is sent for its tasks, the technical log only when another run of the day did them, else pushed then (`Result.deferred`, `machinechecks.settle_28`). PASS and still-waiting go to the technical log's 「上机核对」 section only (written with the day's report, not in it) |
| ⚠️ 森空岛给了不止一个终末地角色，没有读 | group | Skland listed more than one Endfield role for the account (`skland.SklandMultiRole`), so the remote App's Endfield numbers were not read rather than guessed; pushed through errwatch, once per Skland session the relay makes (`resources.skland_session`) |
| ⚠️ <游戏>日志里有没查清的报错 | group | a round AUTO-MAS booked as a success, whose outcome checks all passed, has ERROR lines in the game's own log (the AUTO-MAS history copy) that match no entry of `relay/ark_relay/features/gamelog_errors.txt` (`outcome.check_round`, from `handle._handle_success`): one push per round through errwatch with its own title, the number of unlisted kinds in plain words, and the raw lines as one red item in the technical log. Each entry is `recovered` (the program got past it in the same round) or `not-a-fault` (only those on the NOT_A_FAULT list in `test_verify_maa.py`), with a real sample line it must match. The user, 2026-10-11 17:43: 「如果不是自己好了禁止只进日报」 |
| 🩺 开机自检没过 | group | a boot-time assumption (process table, AUTO-MAS API, its logon task, the client-update settings handed to AUTO-MAS, every AUTO-MAS setting the relay reads still where it looks (`ark_relay/core/mastercfg.py`, item 「中继要读的调度程序设置都在原处」; one line per feature that cannot be read: which setting, which column, what goes wrong), writable dirs, a channel) does not hold; the shift may not run |
| ⚠️ 调度程序升级后，中继有设置读不到 | group | right after the pre-update installed a new AUTO-MAS and its backend reported the new version (`preupdate.run_automas` → `after_update` → `selfcheck.report_contract`), a setting the relay reads (`mastercfg.CONTRACT`) is in neither the place it looks nor the old Info place masuser accepts; one line per feature (e.g. 「中继读不到方舟的关卡设置（关卡一栏里找不到），开跑前查关卡、明日安排、手机上显示和修改关卡都不对了」), each time. The boot self-check runs before the pre-update, so without this the 10-14 08:46 install of v5.7.0-beta.3 (stage items moved from Info to Stage) went 13 hours with no alarm. Not muted: the readers treat a missing value as "not set" and say nothing themselves |
| 🛑 没能停干净 | group | estop failed |
| 🔌 中继停了，自己重开没成功 | group | the watchdog (packaging/watchdog/ark_watchdog.py, `ALERT_DOWN`) found the relay not running and starting it again failed 3 times in a row, 30 s apart; once until it is back. It carries the last lines of `start-error.txt` (`packaging/launch.py`) when a start died with a Python error in that stretch, else a line saying there is no such record. The relay that would normally push is the thing that is down (08-15: a round lost with nobody watching). The other way round, the relay starts a watchdog that is down and was not stopped on purpose (`relay/watchdog_guard.py`). A start counts only when the watchdog reaches running and is still running 5 s later (one that stops while starting is a failed start), and finding it stopped again at the next look after a start counts as a failure too; 3 failures in a row go out as 「🩺 中继自己报错了」 (errwatch) with 「看门服务留不住：中继连着 3 次查看都发现它停了（原因）…要人到游戏机上看一眼。」 (`ALERT_GAVE_UP`), once until a look finds it running. A watchdog service that one look found installed and a later look cannot find at all (deleted; no stop marker from this boot, which `switch.py uninstall` writes before removing it) goes out the same way, once until it is seen again, with 「看门服务不见了…」 (`MISSING_AFTER_SEEN`, a WARNING) |
| 🔌 中继反复崩溃重开 | group | the watchdog (`ALERT_CRASHLOOP`) had to start the relay 5 times within 30 minutes (`LOOP_STARTS` / `LOOP_WINDOW_S`), although looks in between found it running: it keeps dying a while after each start, so it runs no task, pushes nothing and never powers off, and 「中继停了」 never comes because each look that finds it running resets that count (2026-10-10 16:28: 15 restarts, no alarm). At most once an hour; not when 「中继停了」 already went out for the same stretch; starts during a shutdown or logoff are not counted. Like 「中继停了」, it carries the last lines of `start-error.txt` in the data folder (`packaging/launch.py`: a start that died with a Python error before the relay's log was open) when one was written in that time, else says there is none |
| 🔌 游戏机开着，没人登录 | group | the watchdog (`ALERT_NOBODY`): the machine has been up 15 minutes with nobody logged on, and the packaged relay runs only in a logon session; once until someone logs on |
| 🔌 看门服务没能正常检查 | group | the watchdog (`ALERT_BROKEN`): 3 looks in a row (`TICK_ERROR_LIMIT`) ended in a Python exception, each traceback written to watchdog.log; while that lasts a stopped relay is neither restarted nor reported. Once per run of failed looks, retried with backoff (`PUSH_BACKOFF_MAX_S`, 30 min) until delivered; a look that ends cleanly re-arms it |
| ⚠️ 终末地 MaaEnd 卡住，已结束它让 AUTO-MAS 接着走 | group | MaaEnd's plugin crashed, its plugin is gone, or no step got done in maafw.log for 10 minutes while 「运行」 (a log still being written while MaaFW retries the same step is not progress; the number is runwatch's one stall table); the relay ended MaaEnd.exe and AUTO-MAS judges the run from MaaEnd's log (`maaend_watchdog.py`; 2026-10-01: 40 minutes lost on a dead plugin). This ⚠️ is the event's one group push: the 「MaaEnd 卡死」 WARNING logged after it carries errwatch.group_pushed (pushed by errwatch only when the ⚠️ did not reach the group robot), and the plugin's crash line is INFO (2026-10-11). A MaaEnd that completed every task and only failed to exit (the 09-28 41-minute gap; upstream MXU#371) is not the watchdog's: AUTO-MAS v5.7.0-beta.2 ends it right after recording the result (app/task/MaaEnd/AutoProxy.py `_wait_maaend_stage`, app.log 「MaaEnd 队列已结束但进程未退出，正在中止脚本进程」). The outcome check's 「🟠 MaaEnd … 任务全部完成，但跑完没自己退出」 line for that run is a WARNING marked `errwatch.recovered()` (daily report, 自己好了, not pushed) with one 「自愈待查」 red item in the technical log when that AUTO-MAS line follows the run's result line within 60 s (`collector._automas_ended_maaend`, `handle._mark_no_self_exit`); without it the line is pushed. The WARNING line 「MaaEnd 卡死（PID …）：…；已结束」 is logged for every kill and is not marked recovered, so errwatch still pushes it as 「🩺 中继自己报错了」 |
| ⚠️ 终末地 MaaEnd 卡死，没能结束 | group | same, but ending MaaEnd.exe failed; it stays hung until AUTO-MAS's own limit. Same one-push rule as the row above; machine check #31's FAIL (🔬) still follows as a check of its own |
| ⚠️ 终末地看门狗读不到 MaaEnd 的运行日志 | group | the MaaEnd watchdog found MaaEnd running with not one line of maafw.log readable, so it cannot judge a hang and never kills on that (`maaend_watchdog._blind_alarm`, alert=True); once per MaaEnd PID, forgotten when that MaaEnd is gone. The 「看门狗读不到 maafw.log」 WARNING follows it |
| ⏱️ <game>（<script>）跑超时，AUTO-MAS 正在重试 | group | every 运行超时/进程超时 line in AUTO-MAS's app.log, pushed while AUTO-MAS still retries (`runwatch.py`, 2026-10-01: three two-hour OK-WW timeouts, no alarm for six hours); a run a person started from AUTO-MAS itself too, saying so. |
| ⏰ <queue>超时还没跑完 | group | a queue AUTO-MAS still shows running whose running script has not moved for its stall limit, whose current attempt is past that script's hard cap, or whose shift is past the shift cap (`runwatch.py`, one table: `STALL_MIN`, `TASK_HARD_CAP_MIN`, `SHIFT_HARD_CAP_MIN`; nothing guessed from past days), once for that queue run (re-checked every minute). Not when the task running is one a person started from AUTO-MAS itself (`trigger.py`, 10-03 00:43): it is not the shift, and the text would say the shift is still running |
| ⏰ <queue>有脚本一直没出结果 | group | a shift script of this boot still without a record past the shift cap (`runwatch.SHIFT_HARD_CAP_MIN` from the queue's time) while AUTO-MAS does not show that script running or waiting: AUTO-MAS could not be asked, or its task was gone or done but the record never landed (`runwatch.check_overrun`, alert=True; pushed whether or not the relay powers off). Once per shift run (queue + its time), shared with the row above. The user, 2026-10-12 20:04: 「不能压警报…就是有错，但是不报，那是比报错更严重的事情。」 |
| 🆕 预更新 / 🆕 游戏更新 / 🔁 更新后重跑 | info | a game or script changed version (rare); 🆕 游戏更新 also carries the after-update notes of `gameupdate._rerun_script`: a script the red button stopped today is not re-run (`stopped_today`), and an MAA round that already got going is not re-run whole (`texts.update_rerun_refused`) |
| ⚠️ 预更新没能确认 / ⚠️ 游戏更新没能确认 | group | the pre-update (`boot_stages._stage_preupdate`) or the game update (`_stage_gameupdate`, `engine._maybe_deferred_update`) could not confirm an item, each time. The user, 2026-10-06: 「不论多少次什么错误都要发」 |
| ⏸ <script> 进不了游戏，稍后补跑 | group | a MaaEnd run that never got into the game on an official maintenance window or update notice, or any run inside an official maintenance window: every such record, with the official notice it was matched to (「官方依据：…」). His order of 2026-10-06 (every error, every time) replaced the one of 2026-09-02 (「检测到服务器在维护时候就跳过，不报警」) |
| ⚠️ 明日方舟<班>开跑前核到关卡走不到 | group | the stage gate (`stagegate.py`) as shipped (`PULL_FROM_QUEUE = False`), at boot (an MAA queue time within 60 minutes) or within 10 minutes before an MAA queue time: the Fight stage AUTO-MAS will hand MAA is one MAA has no navigation for (its own rules, FightTask.cpp / StageNavigationTask.cpp, on resource/tasks + cache/resource/tasks). MAA is left in the queue, starts and refuses the stage itself (2026-10-10 09:01, YW-4: 「Cannot set stage YW-4」); nothing else in the relay treats that run specially. Once per queue time (state.json `updates.stagegate_dues`, survives a restart). Body: the stage, why (e.g. 「resource/tasks 里找不到 YW-4」), 「MAA 照跑，会被它拒掉」, what to do. Never sent when the task files cannot be read (unknown never blocks; one WARNING per queue time instead) |
| ⚠️ 明日方舟<班>没开跑：关卡走不到 | group | only with `stagegate.PULL_FROM_QUEUE = True` (off as shipped; turning it on needs a USER-SWITCHES.txt line): the stage gate (`stagegate.py`), at boot (an MAA queue time within 60 minutes) or within 10 minutes before an MAA queue time: the Fight stage AUTO-MAS will hand MAA is one MAA has no navigation for (its own rules, FightTask.cpp / StageNavigationTask.cpp, on resource/tasks + cache/resource/tasks), so MAA would stop the whole run at its first task (2026-10-10 09:01, YW-4: 「Cannot set stage YW-4」, nothing done). MAA is taken out of that queue run only and put back afterwards; once per queue time (state.json `updates.stagegate_dues`, survives a restart). Body: the stage, why (e.g. 「resource/tasks 里找不到 YW-4」), what to do; when MAA could not be taken out it says so. Never sent when the task files cannot be read (unknown never blocks). The daily report lists the stopped shifts again |
| 🥚 刷声骸收工 | info | the farm he ordered has ended, on time and with everything put back |
| ⚠️ 刷声骸收工出了问题 | group | the farm ended and its wrap-up says something went wrong (`echofarm.tick_result`, `engine._echo_farm_deadline`, alert=True; a stop by hand - the phone's 「停止刷声骸」 or the red button - through `echofarm.finish` → `MANUAL_TROUBLE` → `phone._push_farm_trouble`, the same `echofarm.push_wrapup`): stopped because OK-WW could not be relaunched or farmed nothing for too long, the end time unreadable, the game left open, the no-claim marker left, the boss setting not put back or the config not found. |
| 🌙 关机被取消 | group | the relay's own power-off command went out and the machine is still up: aborted (a 1075 after the command, 「关机被取消（HH:MM）」) or not down 10 minutes later (「关机没成功（…）」), whoever did it, nobody named (`shutdown._say_if_moment_passed`, alert=True). Once per power-off command. Every other reason the machine stays on is relay.log only, not in the daily report (a shift whose script never records is pushed as 「⏰ <queue>有脚本一直没出结果」 once it is overdue): each is a state whose fault, if any, is pushed on its own path (the list and the code behind each: USER-SWITCHES.txt at shutdown.py:_say_if_moment_passed). Two reasons are the relay losing track and are a WARNING since 2026-10-11, so 🩺 中继自己报错了: the boot time unreadable, and a shift whose records landed while no relay process on this boot saw them |
| ⏰ 故障留机锁到期释放 | group (report) | the fault `alarm_hold` reached its release deadline (10 minutes before the next scheduled power-on) without being cleared first (`engine._check_alarm_hold_expiry`, alert=True). Releases the hold so the scheduled reboot is not missed, and tells the group what fault was still unfixed |
| 🚨 故障留机期间拦下外部关机 | group | while `alarm_hold` was active, an external shutdown request (Event 1074) arrived and `procwatch.ShutdownGuardWatch` ran `shutdown /a` to abort it (or reported the failure exit code if abort failed; alert=True) |
| 🚨 上次故障未修完时被提前关机 | group | on boot, `boot_stages.audit_boot_alarm_hold` found an active `alarm_hold` from the previous boot whose machine powered off before the hold's `until` (or whose saved hold record was corrupt; alert=True) |
| 🖼️ 无音区产出 | group (report) | not a fault: the day's Tacet Suppression drops page, one text line and one image, once per screenshot (`state/tacet-shots-<day>.sent`); section table row 3a. Group robot because it is the channel that carries image messages. The phone switch 「无音区结算截图」 (`tacet_shots`) turns it off. The relay copies it to COS alerts/ like every group push; a report, not an alarm (`scripts/windows/machinecheck_wait.py` reads this route) |
| 🎴 明天开新卡池：<games> | group (report) | not a fault: once per banner (game + start time, state.json `banner_announced`), the day before it opens (`report._announce_banners`, `send_group`). Same COS alerts/ copy and report-only handling as the row above |
| 🎉 明日方舟活动开启 | group (report) | not a fault: once per new or rerun Arknights activity (`ak_activity.step`, `send_group`, deduplicated in `state.json` `marks["ak_activity:*"]`, combining MAA `StageActivityV2.json` and official `ak.hypergryph.com/api/news?category=ACTIVITY`); also enqueues `arknights_activity_open` to the strict 4-category friend-notify event channel (`friend_events.py`) |
| 💳 月卡快到期 | info | a monthly card he registered ends within five days; one a day, all games in one message (user order 2026-09-26 02:47) |
| 📱 配置没改成 / ✗ … | group | his phone order failed - an error, so the group (2026-10-06: every error, every time; `phone._phone_execute`, alert=True); also a batch of our own `order.sh` orders with any ✗ line (`phone.receipt_failed`, `boot_stages._make_collect`, alert=True, the ✗ lines in the body), also an order that waited for the run and failed when drained after it (until 10-06 that one was a red receipt only); a drained order that went through is not pushed |
| ⚠️ 跳过队列没办成 | group | a 「今天跳过」 / 「恢复」 of a queue that did not take effect (`engine._observe_modes`, alert=True); every failure, the body is the modes message. The acknowledgement of one that took stays 「⏭️ 跳过模式」 (log) |
| 🧹 终末地配置清掉了死条目 / ⚠️ 终末地配置里的死条目没能清 | group | `mastercfg.prune_maaend_orphans` deleted master entries MaaEnd no longer defines (each named, 开着/关着) or refused to (why); every time, pushed through errwatch under its own title. Deleting them: an entry for a task MaaEnd neither defines nor labels in its own language pack runs nothing (MaaEnd v2.28 dropped AutoUseSpMedication) and only warns on the remote App every day; it refuses when it cannot read every definition, and backs the file up first (`mastercfg.prune_maaend_orphans`). On relay/USER-SWITCHES.txt; what the user wanted, 2026-09-09 03:49: the remote App's yellow warning fixed, not only alarmed |
| 🧩 终末地新版本改了设置格式，已按原意换写 | info | config maintenance (rare). |
| 🔁 活动结束已切回 1-7 | info | an ended Arknights activity's fixed stage was automatically reverted to 1-7 and MedicineNumb set to 0 (`ak_activity.fallback_expired_stage`) |
| ⚠️ OK-WW 补丁有 N 条没贴上 | group | an OK-WW override no longer binds or no longer matches the new source (`boot_stages._stage_patch_okww`, `_preupdate_okww`), each time. Also when the override file itself is not in place or its master pointer cannot be written (`okww_overlay.OverlayTrouble`, counted as a failure whatever its words) |
| 🗓️ 新的一周 | info | Monday summary of the three weekly gates |
| ⚠️ 剿灭开关关着 | group | at every boot (`boot_stages._annihilation_switch_off`, `annihilation.WeeklyGate.switch_off_line`): MAA's Info.Annihilation is `Close` and AUTO-MAS has no completed record for this game-week (Data.AnnihilationCompletedWeek). Since the 2026-10-11 hand-over (item 13) neither AUTO-MAS nor the relay turns the switch back on, so annihilation would not run again; the relay does not write the setting |
| 🔌 推送通道故障 | group | a channel refused a send that another one took: announced on the group order (robot, then Server酱), every such send |
| 🔄 中继已更新 | log | the notes go into the technical log's 「今天中继改了什么」; the daily report says only 「今天中继更新了 N 次」 |
| 🗓️ 周常 | log | the remote App shows the weekly state |
| ⏭️ 跳过模式 / 🛑 已停一切 / 📱 配置已修改 / ✅ … | log | the answer is on the remote App: per-row receipts for settings, 「机器最近的回执」 for actions |
| ⚙️ 配置已更新 | log | the receipt of our own order (`scripts/mac/order.sh`, the repo inbox: `phone.Inbox.poll`, sent by `boot_stages._make_collect`) whose every line went through: written to relay.log only (CLAUDE.md 「测试不进他眼」). A batch with any ✗ line is 「📱 配置没改成：<name>」, group (row above) |
| 🗂️ 证据包已送出机器 | log | the link is in the failure alarm and in the technical log (「日报各行的证据包、版本和文件」), not in the daily report |
| ⚠️ 自动采集：首趟失败，补跑后全部走完 | group | the morning gathering had failed routes that were retried and walked; pushed to the group so the original failure is investigated (never in the daily report) |
| ⚠️ 自动采集：补跑仍有路线没走通 / 🚩 自动采集：有路线连续两天补跑失败，是复发性问题 | group | a route failing its retry is a failure (`collect_retry.py`); the daily line says it too. |
| 🩹 OK-WW 补丁（N 条） | log | the healthy case |
| 🥚 开始刷声骸 | log | acknowledgement of his order |

### Recovered by itself: not sent, the daily report carries it (2026-10-06 05:07)

What the user wants, 2026-10-06 05:07: 「报错后自己好了的，只进日报、不进群。本来不就这样吗？本来不就是
他自己弄好的，自己能修好的东西，不进报错里吗？」 That is the requirement; whether a row below really
recovered is a reason, not his words: each place is on relay/USER-SWITCHES.txt with the code that
checks the later success and the code that pushes when there is none (relay/tests/test_texts.py
refuses a verdict without such a source). Nothing below is sent through `notify` at
all - not to the group, not to Server酱: the caller writes one INFO line to relay.log
(「…只进日报」), and the daily report shows the event. What did **not** recover keeps
its group row above, every time. `relay/tests/test_alarm.py` checks that none of these
titles is sent, and the behaviour.

Every row here also writes one red item to the technical log (「自愈待查：<where>：<first
reason>」, `statestore.self_heal`), each time, and it stays unhandled until a session marks it
with `scripts/mac/techlog.py handled`. The user, 2026-10-11 17:44: 「只进日报的东西只允许是他
自己好了，可以不报警，但你们必须有人要去查，去看是什么情况。」 The same holds for every WARNING
marked `errwatch.recovered()` (errwatch writes the red item). `test_texts.py` fails a
`normal-state - recovered:` line in USER-SWITCHES.txt whose code writes no red item, and
`test_evidence.py` checks the writing.

Nothing else may stay out of the group (the user, 2026-10-11 17:43: 「你们有多少东西只进日报不去修的？
如果不是自己好了禁止只进日报」): what is not a fault at all is on the NOT_A_FAULT list in `test_texts.py`,
each with its source. Work that is ours rather than his - 「上游导出代码变了」
(`boot_stages._stage_evidence_sources`)
- is a red item in the technical log, and its WARNING still reaches the group every boot until the
pin is renewed. A relay.log upload that failed while an errwatch push went out is said inside that
push (texts.EVIDENCE_UPLOAD_FAILED), and the final upload before
power-off failing is a plain WARNING (`shutdown.ShutdownExecutionFSM.on_enter_staging`).

| Title (relay.log only) | The daily report shows it as | Not recovered: what goes to the group |
|---|---|---|
| ⚠️ <script> 中途失败过，重试后成功 | the failed run's row (↻ 「后来在 HH:MM 那趟重试里做成了」, or ❌ with what failed; its evidence link goes to the technical log), and the run that got through (`handle._flush_pending`) | no later success: 「❌ <script> 失败」 / 「❌ <游戏><班>没跑成」 |
| ⚠️ <script> 更新时失败过，重跑后成功 | the streak as ↪️ rows (「游戏更新后重跑」 / 「终末地装了新版后自己重启」, the version to the technical log; `ledger.episode_kinds` 「update」); a failure in the streak not caused by the update keeps its own row | the same final alarms |
| ⚠️ <游戏><班>失败过，补跑后走通了 | the make-up line 「<游戏><班>失败后自动补跑「…」，走通了（原来失败于：…）」 (`report.makeup_line`) and the failed run's row (「后来在 HH:MM 那趟补跑里做成了」) | the make-up did not go through, or there was none: 「❌ <游戏><班>没跑成」 |
| (an attempt AUTO-MAS recorded as a restart: 「游戏更新成功，即将重启任务」, 「模拟器启动失败」, 「未捕获到日志」) | not pushed when it lands: held like a failure, the attempts after it decide (`handle._handle`, `_hold_restart`). A later success heals it - also one whose record landed first (the rows above; ↪️ for a game update, 「ℹ️ 终末地装新版后自己重启 N 次」 for MaaEnd's stub; an emulator launch miss has no row, the user's 2026-09-14 choice) | a later failure is alarmed as usual; no record after it: the final alarm about it, with the line 「HH:MM 开始的这一次，AUTO-MAS 记的结果是「…」…这次之后没有再跑出一次记录。」 |
| ⚠️ 终末地装新版重启了这一趟（前面那趟已做完） | ↪️ 「终末地装了新版后自己重启，用掉一次重试」 (`handle._drop_update_after_done`; the version goes to the technical log); the shift's round was already done | - (the round is done; when it is not, the restart is held and the final alarm names the update) |
| 🔁 自动采集：只补跑失败的路线 | 「自动采集补跑：走通 … / 仍失败 … / 没结论 …」 (`report.retry_line`; `collect_retry.maybe_run` logs the start) | 「⚠️ 自动采集：补跑仍有路线没走通」 / 「🚩 …复发性问题」 (rows above) |
| relay.log 「推送传输失败 N 次，第 M 次送到了」 / 「Server酱 前面的地址没送到…，换 … 送到了」 | the technical log's 「中继自己记下的报错」, tagged 自己好了 (`notify._post`, `ServerChan.send_text`, `errwatch.recovered()`); each failed attempt before it is an INFO line | every attempt failed: the caller's WARNING / ERROR (「…推送失败」, 「通知一条渠道都没送到」) and 🔌 推送通道故障 |

`scripts/mac/push.py` on the Mac follows the same rule and the same order, with
`--all` to override.

### A copy of every group alarm on COS (2026-10-06)

The user, 2026-10-06 00:23: 「中继每往群里发一条报警，就同时抄一份给 Mac」. Every
message that went to the group route and was delivered (`send(..., alert=True)`
routed `group`, `send_group`, and the 🔌 channel-outage notice, which goes out
on the group order) is appended to `state/alerts/<Beijing YYYYMMDD>.jsonl` and the
whole day file is PUT, privately, to the evidence bucket as
`alerts/<Beijing YYYYMMDD>.jsonl` (`notify.py`). One JSON object per line with
exactly `ts` (Beijing time, `YYYY-MM-DD HH:MM:SS`, computed from UTC), `game`,
`title`, `text`, `version`, `evidence_run`, `channel` (empty string when unknown),
then since 2026-12-07 `class`, `hold`, `fault_id` (`errwatch.FIELDS`):

- `class`: `fault` (something broke, someone has to act), `notice` (someone should
  know and may act, the machine is not held) or `info` (a heads-up only, not a fault).
  `notify._HOLD_EXEMPT` is the one table of non-fault alarm titles; everything else
  sent with `alert=True`, and every errwatch push, is `fault`. `send_group` heads-ups
  (banners, gacha, the activity top-up) are `info`.
- `hold`: this alarm holds the machine (alarm_hold). False for `notice`/`info` and for
  an errwatch fault logged with `errwatch.no_hold()`.
- `fault_id`: 12 hex chars, the same for the same kind of fault (errwatch: the
  signatures of the records in the push; otherwise the title with numbers, paths and
  ids blanked). The Mac dedupes on it instead of the first words of the text.

A reader meeting an older row without these three treats it as `fault`, held. This is
not a notification: nothing is pushed for it, and a COS failure is one WARNING
in relay.log; the next alarm or the next boot sends the day again.

The same row is also POSTed straight to the Mac (2026-10-11, `macpush.py`; the
user, 18:25, on the Mac polling COS: 「又在那轮询你们他妈只会做轮询是吗」):
`POST $ARK_ALERT_PUSH_URL` (default `http://100.110.87.36:8931/alert`),
`Content-Type: application/json; charset=utf-8`, one object per request, exactly
the fields above; 2xx is delivered. The row is queued in
`state/mac-push-queue.json` first and dropped only once the Mac took it; a
timeout (3 s), a refused connection, a 5xx, 408 or 429 keeps it for the next
alarm or the next boot (oldest first), any other 4xx drops it. The Mac being
off is a normal state: INFO in relay.log, nothing pushed. A resend after a lost
answer can repeat a row; the Mac tells them apart by `(ts, title)`.
