"""Adversarial & replay tests for R-14 (Arknights activity open reminder),
strict 3-category friend WeChat event channel + dual hardlock, and the
hardlock-gated MAA OS-4 / MedicineNumb=999 script.
"""
from __future__ import annotations

# ruff: noqa: PLC0415
import http.server
import json
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, require, run_parts, tmpdir

_SHARED = (check, fails, require, tmpdir)
ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT))

_SNOW_BULLETIN_HTML = (
    "<p><strong>一、SideStory「雪山降临1101」限时复刻开启</strong></p>"
    "<p><strong>活动时间：</strong>11月22日 04:00 - 12月06日 03:59</p>"
    "<p><strong>活动关卡开启时间：</strong></p>"
    "<p>◆「圣巡之旅」&amp;「变革之路」&amp;「喀兰之心」：11月22日 04:00 - 12月02日 03:59</p>"
    "<p><strong>二、【雷神推进者】系列，新装限时上架</strong></p>"
    "<p>活动时间：11月22日 04:00 - 12月06日 03:59</p>"
)

_NEWS_PAGE_1 = {
    "code": 0,
    "data": {
        "end": True,
        "list": [
            {"cid": "2808", "displayTime": 1794906000,
             "title": "[活动预告]SideStory「雪山降临1101」复刻即将开启"},
            {"cid": "7352", "displayTime": 1793505600,
             "title": "「时间啊，向前！」创作征集活动开启"},
            {"cid": "4916", "displayTime": 1792845000,
             "title": "[限定寻访·庆典]【将雪投火】限时寻访即将开启"},
        ],
    },
}


class _FakeNotifier:
    def __init__(self, *, fail_group: bool = False):
        self.fail_group = fail_group
        self.group_msgs: list[tuple[str, str]] = []
        self.sent_msgs: list[tuple[str, str]] = []

    def send_group(self, title: str, body: str) -> list[str]:
        if self.fail_group:
            return ["模拟群机器人失败"]
        self.group_msgs.append((title, body))
        return []

    def send(self, title: str, body: str, **_kw) -> list[str]:
        self.sent_msgs.append((title, body))
        return []


def _make_engine(tmp: Path, notifier: _FakeNotifier):
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State

    automas = tmp / "AUTO-MAS"
    (automas / "config").mkdir(parents=True, exist_ok=True)
    (automas / "config" / "QueueConfig.json").write_text(json.dumps({"instances": []}), encoding="utf-8")
    (automas / "config" / "ScriptConfig.json").write_text(json.dumps({"instances": []}), encoding="utf-8")
    state_dir = tmp / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    hist_dir = tmp / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    maa_dir = tmp / "maa"
    maa_dir.mkdir(parents=True, exist_ok=True)

    cfg = Config(
        history_dir=hist_dir,
        automas_dir=automas,
        state_dir=state_dir,
        maa_dir=maa_dir,
        serverchan_key="",
        wecom_bot_url="",
        alert_push_url="",
    )

    class _EmptySrc:
        def fetch(self, _seen):
            return []

    eng = eng_mod.Engine(cfg, source=_EmptySrc(), state=State(state_dir), notifier=notifier)
    eng._scripts_running = lambda: False
    return eng


def _fake_news_get(url: str) -> str:
    if "category=ACTIVITY" in url:
        return json.dumps(_NEWS_PAGE_1, ensure_ascii=False)
    if "/bulletin/2808" in url:
        return json.dumps({"code": 0, "data": {"title": "雪山降临1101", "data": _SNOW_BULLETIN_HTML}},
                          ensure_ascii=False)
    raise AssertionError(f"unexpected url: {url}")


def _part_r14_replay_snow_mountain():
    """Replay 「雪山降临1101」复刻 (StageActivityV2.json + cid=2808): triggers once, dedupes on rerun."""
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import ak_activity, friend_events

    tmp = tmpdir("r14-replay-")
    notifier = _FakeNotifier()
    eng = _make_engine(tmp, notifier)

    # Write StageActivityV2.json with both act46side (active) and TL (already ended 11-22 03:59).
    cache_path = eng.cfg.maa_dir / "cache" / "gui" / "StageActivityV2.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    stage_doc = {
        "Official": {
            "sideStoryStage": {
                "act46side": {
                    "MinimumRequired": "v6.14.0",
                    "Activity": {
                        "Tip": "SideStory「雪山降临1101」复刻",
                        "StageName": "雪山降临1101",
                        "UtcStartTime": "2026/11/22 04:00:00",
                        "UtcExpireTime": "2026/12/02 03:59:59",
                        "TimeZone": 8,
                    },
                    "Stages": [
                        {"Display": "OS-9", "Value": "OS-9", "Drop": "31053"},
                        {"Display": "OS-4", "Value": "OS-4", "Drop": "搓玉效率0.69"},
                    ],
                },
                "TL": {
                    "MinimumRequired": "v6.21.1",
                    "Activity": {
                        "Tip": "SideStory「时间啊，向前！」",
                        "StageName": "时间啊，向前！",
                        "UtcStartTime": "2026/11/01 12:00:00",
                        "UtcExpireTime": "2026/11/22 03:59:59",
                        "TimeZone": 8,
                    },
                },
            }
        }
    }
    cache_path.write_text(json.dumps(stage_doc, ensure_ascii=False), encoding="utf-8")

    now = datetime(2026, 11, 26, 12, 36, tzinfo=SERVER_TZ)
    delivered: list[dict] = []

    def _capture(ev: dict) -> tuple[str, str]:
        delivered.append(ev)
        return "ok", ""

    got1 = ak_activity.step(eng, now=now, get=_fake_news_get, force_news=True,
                            friend_post=_capture, friend_sync=True)
    check("首次触发恰好 1 个活动（双源合并、已结束 TL 不误报）", len(got1), 1)
    check("活动名为雪山降临1101", got1[0].name, "雪山降临1101")
    check("识别为复刻", got1[0].rerun, True)
    check("合并保留 act46side 与 cid=2808 两个别名",
          ("act46side" in got1[0].all_ids(), "cid=2808" in got1[0].all_ids()), (True, True))
    check("群通道推送 1 次", len(notifier.group_msgs), 1)
    title, body = notifier.group_msgs[0]
    check("群标题来自 texts.AK_ACTIVITY_OPEN", title, texts.AK_ACTIVITY_OPEN)
    check("群文案通过 texts.plain()", texts.plain(title) + texts.plain(body), [])
    check("群文案包含雪山降临1101和复刻", ("雪山降临1101" in body, "复刻" in body), (True, True))
    check("state.json 持久化了去重标记",
          eng.state.store.get("marks", "ak_activity:act46side") is not None, True)
    check("好友通道收到 1 条 arknights_activity_open", len(delivered), 1)
    check("好友事件字段完整匹配契约",
          (delivered[0]["category"], delivered[0]["game"], delivered[0]["days_left"],
           delivered[0]["recipient_wechat_id"]),
          (friend_events.CATEGORY_AK_ACTIVITY, "明日方舟", None, "No1Urgot"))

    # Second run must dedupe completely (zero group spam, zero duplicate friend events).
    got2 = ak_activity.step(eng, now=now + timedelta(minutes=30), get=_fake_news_get, force_news=True,
                            friend_post=_capture, friend_sync=True)
    check("二次运行去重，0 重复提醒", len(got2), 0)
    check("群消息仍为 1 条", len(notifier.group_msgs), 1)
    check("好友事件仍为 1 条", len(delivered), 1)

    # Even if cache switches key from act46side to real MAA slot key SSReopen for the SAME event,
    # cross-alias dedupe by name + start date must still suppress duplicates!
    stage_doc["Official"]["sideStoryStage"] = {
        "SSReopen": stage_doc["Official"]["sideStoryStage"]["act46side"]
    }
    cache_path.write_text(json.dumps(stage_doc, ensure_ascii=False), encoding="utf-8")
    got3 = ak_activity.step(eng, now=now + timedelta(hours=1), get=_fake_news_get, force_news=True,
                            friend_post=_capture, friend_sync=True)
    check("同活动换 SSReopen 槽位键仍去重", len(got3), 0)

    # A FUTURE rerun reusing the same SSReopen slot key MUST trigger!
    stage_doc["Official"]["sideStoryStage"]["SSReopen"]["Activity"] = {
        "Tip": "SideStory「墟」复刻",
        "StageName": "墟",
        "UtcStartTime": "2027/01/15 16:00:00",
        "UtcExpireTime": "2027/01/25 03:59:59",
        "TimeZone": 8,
    }
    cache_path.write_text(json.dumps(stage_doc, ensure_ascii=False), encoding="utf-8")
    # Two days before opening: must wait.
    got_early = ak_activity.step(eng, now=datetime(2027, 1, 13, 10, 0, tzinfo=SERVER_TZ),
                                 friend_post=_capture, friend_sync=True)
    check("开服前两天不提前刷屏", len(got_early), 0)
    # Morning of opening day (before 16:00): must notify 「今日开启」.
    got_day = ak_activity.step(eng, now=datetime(2027, 1, 15, 9, 0, tzinfo=SERVER_TZ),
                               friend_post=_capture, friend_sync=True)
    check("后续复刻复用 SSReopen 槽位正常触发", len(got_day), 1)
    check("开服当日早班文案写「今日开启」", "今日开启" in notifier.group_msgs[-1][1], True)

    # Group failure must NOT mark state.json so next tick retries.
    tmp_fail = tmpdir("r14-retry-")
    bad_notifier = _FakeNotifier(fail_group=True)
    eng_fail = _make_engine(tmp_fail, bad_notifier)
    got_fail = ak_activity.step(eng_fail, now=now, get=_fake_news_get, force_news=True)
    check("群推送失败时不计已提醒", (len(got_fail), eng_fail.state.store.section("marks")), (0, {}))
    bad_notifier.fail_group = False
    got_ok = ak_activity.step(eng_fail, now=now, get=_fake_news_get, force_news=True)
    check("群恢复后下轮补发成功", (len(got_ok), len(bad_notifier.group_msgs)), (1, 1))


def _part_r14_engine_tick_integration():
    """Engine.tick() automatically detects an open Arknights activity and dedupes on tick 2."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import friend_events

    tmp = tmpdir("r14-tick-")
    notifier = _FakeNotifier()
    eng = _make_engine(tmp, notifier)
    now = datetime.now(tz=SERVER_TZ)
    cache_path = eng.cfg.maa_dir / "cache" / "gui" / "StageActivityV2.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({
        "Official": {
            "sideStoryStage": {
                "act_live_test": {
                    "Activity": {
                        "Tip": "SideStory「测试活动」",
                        "StageName": "测试活动",
                        "UtcStartTime": (now - timedelta(hours=2)).strftime("%Y/%m/%d %H:%M:%S"),
                        "UtcExpireTime": (now + timedelta(days=5)).strftime("%Y/%m/%d %H:%M:%S"),
                        "TimeZone": 8,
                    }
                }
            }
        }
    }, ensure_ascii=False), encoding="utf-8")

    eng.tick()
    check("Engine.tick 首次触发群提醒", len(notifier.group_msgs), 1)
    q = friend_events.FriendEventQueue(eng.cfg.state_dir)
    check("Engine.tick 首次写入好友事件队列", len(q.pending()), 1)
    check("好友事件类别为 arknights_activity_open", q.pending()[0]["category"], "arknights_activity_open")

    eng.tick()
    check("Engine.tick 二次运行不重复推群", len(notifier.group_msgs), 1)
    check("Engine.tick 二次运行不重复入队", len(q.pending()), 1)


def _part_friend_events_allowlist_and_integrations():
    """Positive tests for all 3 categories + adversarial hard-rejection of everything else."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import friend_events, phone, report

    tmp = tmpdir("friend-allow-")
    state_dir = tmp / "state"
    state_dir.mkdir()
    now = datetime(2026, 11, 26, 21, 30, tzinfo=SERVER_TZ)

    # 1. All 3 positive categories pass validation and enqueue idempotently.
    e1 = friend_events.build_event(
        event_id="b-1",
        category="next_day_new_banner",
        game="终末地",
        days_left=1,
        title="🎴 明天开新卡池：终末地",
        text="· 终末地 11-27 12:00 开 新干员",
        now=now,
    )
    e2 = friend_events.build_event(
        event_id="mc-1",
        category="monthcard_expiring_5d",
        game="鸣潮",
        days_left=5,
        title="💳 月卡快到期",
        text="鸣潮月卡还剩 5 天",
        now=now,
    )
    e2_zero = friend_events.build_event(
        event_id="mc-0",
        category="monthcard_expiring_5d",
        game="明日方舟",
        days_left=0,
        title="💳 月卡快到期",
        text="明日方舟月卡还剩 0 天",
        now=now,
    )
    e3 = friend_events.build_event(
        event_id="ak-1",
        category="arknights_activity_open",
        game="明日方舟",
        days_left=None,
        title="🎉 明日方舟活动开启",
        text="明日方舟支线活动（复刻）「雪山降临1101」已开启。",
        now=now,
    )
    e4 = friend_events.build_event(
        event_id="ef-filler-1",
        category="endfield_essence_filler",
        game="终末地",
        days_left=None,
        title="🎯 终末地基质刷取已切刷垫子",
        text="终末地目标武器「甜美交易」基质已刷齐，已切回随机地区刷垫子，刻写券已关闭。\n可按需勾选下一把要刷的目标武器。",
        now=now,
    )
    q = friend_events.FriendEventQueue(state_dir)
    for ev in (e1, e2, e2_zero, e3, e4):
        check(f"正例放行 {ev['event_id']}", q.enqueue(ev), True)
    check("相同 event_id 幂等去重返回 False", q.enqueue(e1), False)
    check("相同基质 event_id 幂等去重返回 False", q.enqueue(e4), False)
    check("队列恰有 5 条有效事件", len(q.pending()), 5)
    check("seen_ids 记录 5 条", len(q.seen_ids()), 5)

    # 2. Adversarial negative cases: ALL MUST raise ValueError!
    bad_cases = [
        ("报错类别", dict(event_id="x1", category="error", game="明日方舟", title="通知", text="正文")),
        ("报警类别", dict(event_id="x2", category="alarm", game="明日方舟", title="通知", text="正文")),
        ("日报类别", dict(event_id="x3", category="daily_report", game="明日方舟", title="通知", text="正文")),
        ("终末地活动类别", dict(event_id="x4", category="endfield_activity_open", game="终末地", title="通知", text="正文")),
        ("终末地伪装成方舟活动", dict(event_id="x5", category="arknights_activity_open", game="终末地", title="🎉 活动开启", text="终末地活动")),
        ("鸣潮伪装成方舟活动", dict(event_id="x6", category="arknights_activity_open", game="鸣潮", title="🎉 活动开启", text="鸣潮活动")),
        ("明日方舟伪装成终末地基质切刷垫子", dict(event_id="x6b", category="endfield_essence_filler", game="明日方舟", title="🎯 终末地基质刷取已切刷垫子", text="正文")),
        ("鸣潮伪装成终末地基质切刷垫子", dict(event_id="x6c", category="endfield_essence_filler", game="鸣潮", title="🎯 终末地基质刷取已切刷垫子", text="正文")),
        ("终末地基质切刷垫子带 days_left 硬拒", dict(event_id="x6d", category="endfield_essence_filler", game="终末地", days_left=1, title="🎯 终末地基质刷取已切刷垫子", text="正文")),
        ("终末地基质切刷垫子伪装报警标题 ⚠️", dict(event_id="x6e", category="endfield_essence_filler", game="终末地", title="⚠️ 基质刷取没能切成刷垫子", text="正文")),
        ("未知游戏卡池", dict(event_id="x7", category="next_day_new_banner", game="原神", days_left=1, title="🎴 明天开新卡池", text="正文")),
        ("月卡剩余 6 天硬拒", dict(event_id="x8", category="monthcard_expiring_5d", game="明日方舟", days_left=6, title="💳 月卡快到期", text="还剩 6 天")),
        ("月卡已过期 -1 天硬拒", dict(event_id="x9", category="monthcard_expiring_5d", game="明日方舟", days_left=-1, title="💳 月卡快到期", text="已过期")),
        ("月卡 days_left=None 硬拒", dict(event_id="x10", category="monthcard_expiring_5d", game="明日方舟", days_left=None, title="💳 月卡快到期", text="无天数")),
        ("月卡 days_left=True 硬拒", dict(event_id="x11", category="monthcard_expiring_5d", game="明日方舟", days_left=True, title="💳 月卡快到期", text="布尔值")),
        ("错误微信号 filehelper", dict(event_id="x12", category="arknights_activity_open", game="明日方舟", title="🎉 明日方舟活动开启", text="正文", recipient_wechat_id="filehelper")),
        ("错误微信号 文件传输助手", dict(event_id="x13", category="arknights_activity_open", game="明日方舟", title="🎉 明日方舟活动开启", text="正文", recipient_wechat_id="文件传输助手")),
        ("空微信号", dict(event_id="x14", category="arknights_activity_open", game="明日方舟", title="🎉 明日方舟活动开启", text="正文", recipient_wechat_id="")),
        ("伪装报警标题 ❌", dict(event_id="x15", category="arknights_activity_open", game="明日方舟", title="❌ MAA 失败", text="正文")),
        ("伪装日报标题 📋", dict(event_id="x16", category="next_day_new_banner", game="明日方舟", days_left=1, title="📋 日报", text="正文")),
        ("空正文", dict(event_id="x17", category="arknights_activity_open", game="明日方舟", title="🎉 明日方舟活动开启", text="   ")),
    ]
    for label, kw in bad_cases:
        raised = False
        try:
            friend_events.build_event(now=now, **kw)
        except ValueError:
            raised = True
        check(f"硬拒 {label}", raised, True)

    # 3. End-to-end integration with report._announce_banners (category 1).
    tmp_b = tmpdir("friend-banner-")
    notifier_b = _FakeNotifier()
    eng_b = _make_engine(tmp_b, notifier_b)
    bnow = datetime(2026, 11, 26, 21, 30)  # naive Beijing time, matching report._compose_daily!
    nxt = {
        "明日方舟": (datetime(2026, 11, 27, 16, 0), "新六星「示例卡池」"),
        "鸣潮": (datetime(2026, 11, 27, 10, 0), "新五星「海汐之歌」"),
        "终末地": (datetime(2026, 11, 29, 12, 0), "后天开的不该报"),
    }
    report._announce_banners(eng_b, bnow, nxt)
    check("原群播报正常发出 1 条", len(notifier_b.group_msgs), 1)
    qb = friend_events.FriendEventQueue(eng_b.cfg.state_dir)
    check("report._announce_banners 写入 2 条次日卡池好友事件", len(qb.pending()), 2)
    check("次日卡池事件游戏为鸣潮和明日方舟",
          [ev["game"] for ev in qb.pending()], ["鸣潮", "明日方舟"])
    check("次日卡池事件均指向 No1Urgot",
          all(ev["recipient_wechat_id"] == "No1Urgot" for ev in qb.pending()), True)

    # 4. End-to-end integration with Engine._monthcard_notice & phone.due_items (category 2).
    tmp_mc = tmpdir("friend-mc-")
    notifier_mc = _FakeNotifier()
    eng_mc = _make_engine(tmp_mc, notifier_mc)
    # 按游戏机北京时区 SERVER_TZ 取今日日期，避免日本 00:00–00:59 跨日时与 phone.due_notice 差一天
    today = datetime.now(tz=SERVER_TZ).date()
    phone.apply(eng_mc.state.dir, {"game": "明日方舟", "left": 3}, today=today)
    phone.apply(eng_mc.state.dir, {"game": "终末地", "left": 6}, today=today)  # >5d: must NOT trigger
    eng_mc._monthcard_notice()
    check("原月卡提醒正常发出 1 条", len(notifier_mc.sent_msgs), 1)
    qmc = friend_events.FriendEventQueue(eng_mc.cfg.state_dir)
    check("月卡好友事件只收 <=5 天的 1 条（6 天被排除）", len(qmc.pending()), 1)
    check("月卡好友事件字段准确",
          (qmc.pending()[0]["category"], qmc.pending()[0]["game"], qmc.pending()[0]["days_left"]),
          ("monthcard_expiring_5d", "明日方舟", 3))

    # 5. Category 4 helper: emit_endfield_essence_filler idempotency & schema.
    tmp_ef = tmpdir("friend-ef-")
    sd_ef = tmp_ef / "state"
    sd_ef.mkdir()
    sent_ef: list[dict] = []
    ok1 = friend_events.emit_endfield_essence_filler(
        sd_ef, "2026-11-27/endfield/MaaEnd-09-10-00", ["玉中身", "唤月"],
        now=now, post=lambda ev: (sent_ef.append(ev) or ("ok", "")), sync=True,
    )
    ok2 = friend_events.emit_endfield_essence_filler(
        sd_ef, "2026-11-27/endfield/MaaEnd-09-10-00", ["玉中身", "唤月"],
        now=now, post=lambda ev: (sent_ef.append(ev) or ("ok", "")), sync=True,
    )
    check("终末地基质切刷垫子同 run_id 幂等只发 1 次", (ok1, ok2, len(sent_ef)), (True, False, 1))
    check("终末地基质切刷垫子事件字段准确",
          (sent_ef[0]["category"], sent_ef[0]["game"], sent_ef[0]["days_left"],
           sent_ef[0]["recipient_wechat_id"], sent_ef[0]["event_id"]),
          ("endfield_essence_filler", "终末地", None, "No1Urgot",
           "endfield_essence_filler:2026-11-27/endfield/MaaEnd-09-10-00"))


def _part_friend_events_dual_hardlock_and_http():
    """HARDLOCK + HARDLOCK_WECHAT dual lock guarantees 0 outbound; unlocking drains cleanly over HTTP."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import friend_events

    received: list[dict] = []
    paths_hit: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            paths_hit.append(self.path)
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            received.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, _fmt, *_args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}/friend-notify"

    try:
        from ark_relay.core import engine as engine_mod
        from ark_relay.features import ak_activity, hardlock as hl
        check("engine.LOCKED_STEPS 包含 明日方舟活动提醒", "明日方舟活动提醒" in engine_mod.LOCKED_STEPS, True)

        def _valid_release(kind: str) -> dict:
            return {
                "release": {
                    "problems": [
                        {"ledger_id": x, "problem": "p", "fix": "f", "test": "t", "evidence": "/e", "rc": 0}
                        for x in hl.LEDGERS[kind]
                    ],
                    "unresolved": 0,
                    "confirmed_root_cured": True,
                    "fixed_by": ["fixer-1"],
                    "main_sessions": ["main-1"],
                    "verifier": {
                        "agent_id": "verifier-9",
                        "question": hl.QUESTION,
                        "verdict": hl.VERDICT,
                        "transcript": "/t",
                    },
                }
            }

        tmp = tmpdir("friend-lock-")
        sd = tmp / "state"
        sd.mkdir()
        now = datetime(2026, 11, 26, 12, 36, tzinfo=SERVER_TZ)

        # Lock 1: HARDLOCK.json active -> 0 outbound & ak_activity.step returns [].
        (sd / "HARDLOCK.json").write_text(json.dumps({"locked": True, "reason": "全局硬锁"}), encoding="utf-8")
        check("HARDLOCK.json 判定为硬锁", friend_events.is_hardlocked(sd), True)
        fake_eng = type("E", (), {"cfg": type("C", (), {"state_dir": sd, "automas_dir": None, "maa_dir": None})()})()
        check("硬锁态 ak_activity.step 零执行零外发", ak_activity.step(fake_eng, now=now), [])
        added = friend_events.emit_arknights_activity_open(
            sd, "act46side", "🎉 明日方舟活动开启", "雪山降临1101已开启", now=now, url=url, sync=True
        )
        check("硬锁态事件可本地入队", added, True)
        check("HARDLOCK 锁态零触发外发", len(received), 0)

        # Sticky check: deleting HARDLOCK.json or writing {"locked": False} does NOT unlock!
        (sd / "HARDLOCK.json").unlink()
        check("删掉 HARDLOCK.json 仍粘性锁定", friend_events.is_hardlocked(sd), True)
        (sd / "HARDLOCK.json").write_text(json.dumps({"locked": False}), encoding="utf-8")
        check("伪造 locked=False 不能解 HARDLOCK", friend_events.is_hardlocked(sd), True)

        # Release HARDLOCK.json via valid release, while HARDLOCK_WECHAT.json active -> still 0 outbound.
        (sd / "HARDLOCK.json").write_text(json.dumps(_valid_release("relay"), ensure_ascii=False), encoding="utf-8")
        (sd / "HARDLOCK_WECHAT.json").write_text(json.dumps({"locked": True, "reason": "微信硬锁"}), encoding="utf-8")
        check("HARDLOCK_WECHAT.json 单独生效也判定为硬锁", friend_events.is_hardlocked(sd), True)
        friend_events.flush_pending(sd, url=url)
        check("HARDLOCK_WECHAT 锁态零触发外发", len(received), 0)

        # Corrupt HARDLOCK_WECHAT.json -> fail-closed, 0 outbound.
        (sd / "HARDLOCK_WECHAT.json").write_text("{corrupt", encoding="utf-8")
        check("损坏锁文件按锁定处理（fail-closed）", friend_events.is_hardlocked(sd), True)
        friend_events.flush_pending(sd, url=url)
        check("损坏锁文件零触发外发", len(received), 0)

        # Unlock HARDLOCK_WECHAT.json with valid W-01..W-03 release, then inject a tampered row.
        (sd / "HARDLOCK_WECHAT.json").write_text(json.dumps(_valid_release("wechat"), ensure_ascii=False), encoding="utf-8")
        check("双锁均经合规 release 解除后判定为未锁", friend_events.is_hardlocked(sd), False)
        qpath = sd / friend_events.QUEUE_FILE
        rows = json.loads(qpath.read_text(encoding="utf-8"))
        rows.append({
            "event_id": "tampered-1",
            "category": "arknights_activity_open",
            "game": "明日方舟",
            "days_left": None,
            "title": "🎉 篡改测试",
            "text": "企图发到文件传输助手",
            "recipient_wechat_id": "filehelper",
            "created_at": now.isoformat(timespec="seconds"),
        })
        qpath.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

        # Verify default URL is strictly isolated /friend-notify and alarm root `/` is hard-refused (0 HTTP calls).
        check("默认好友投递地址为专用 /friend-notify 端点",
              friend_events.DEFAULT_FRIEND_NOTIFY_URL, "http://100.110.87.36:8931/friend-notify")
        for bad_url in (
            "http://100.110.87.36:8931",
            "http://100.110.87.36:8931/",
            "http://100.110.87.36:8931/friend-event",
            f"http://127.0.0.1:{port}/",
            f"http://127.0.0.1:{port}",
        ):
            rejected = False
            try:
                friend_events.validate_notify_url(bad_url)
            except ValueError:
                rejected = True
            check(f"拒绝不合规好友投递地址 {bad_url}", rejected, True)
        check("允许专用 /friend-notify 地址",
              friend_events.validate_notify_url("http://100.110.87.36:8931/friend-notify"),
              "http://100.110.87.36:8931/friend-notify")
        check("允许独立端口专用路径",
              friend_events.validate_notify_url("http://127.0.0.1:18931/friend-notify"),
              "http://127.0.0.1:18931/friend-notify")

        left_bad = friend_events.flush_pending(sd, url=f"http://127.0.0.1:{port}/")
        check("尝试向报警根路径 '/' 投递：零 HTTP 请求且事件保留在队列", (left_bad, len(received), paths_hit), (2, 0, []))

        left = friend_events.flush_pending(sd, url=url)
        check("解封后队列清零", left, 0)
        check("仅 1 条合规事件送达 Mac，篡改事件被拦截", len(received), 1)
        check("仅投递到专用 /friend-notify 路径", paths_hit, ["/friend-notify"])
        check("送达事件收件人为 No1Urgot", received[0]["recipient_wechat_id"], "No1Urgot")
        check("送达事件 event_id 准确", received[0]["event_id"], "arknights_activity_open:act46side")
    finally:
        srv.shutdown()
        srv.server_close()


def _part_set_maa_os4_medicine999():
    """Verify set_maa_os4_medicine999.py: --check (0/2), HARDLOCK RC=4, --apply backup + write + 8-field verify."""
    script_path = REPO / "scripts" / "windows" / "set_maa_os4_medicine999.py"
    require("锁控脚本存在", script_path.is_file(), str(script_path))

    state: dict = {
        "calls": [],
        "drop_medicine": False,
        "user": {
            "Info": {"Name": "arknights", "Status": True, "RemainedDay": -1},
            "Stage": {
                "StageMode": "Plan-UUID",
                "Stage": "1-7",
                "Stage_1": "CE-6",
                "Stage_2": "LS-6",
                "Stage_3": "AP-5",
                "MedicineNumb": 0,
            },
            "Task": {
                "IfFight": False,
                "IfActivityFirst": True,
                "Annihilation": "Annihilation",
            },
        },
    }

    class _MasHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            state["calls"].append((self.path, body))
            if self.path == "/api/scripts/get":
                reply = {
                    "code": 200,
                    "data": {
                        "S-MAA": {"Info": {"Name": "MAA", "Path": r"D:\ark\maa"}},
                        "S-END": {"Info": {"Name": "MaaEnd", "Path": r"D:\ark\maaend"}},
                    },
                }
            elif self.path == "/api/scripts/user/get":
                reply = {"code": 200, "data": {"U-AK": state["user"]}}
            elif self.path == "/api/scripts/user/update":
                patch = body.get("data") or {}
                for grp, vals in patch.items():
                    state["user"].setdefault(grp, {})
                    for k, v in vals.items():
                        if state["drop_medicine"] and grp == "Stage" and k == "MedicineNumb":
                            continue
                        state["user"][grp][k] = v
                reply = {"code": 200, "message": "ok"}
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(reply, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, _fmt, *_args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MasHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base_url = f"http://127.0.0.1:{port}"
    py = sys.executable

    try:
        tmp = tmpdir("maa-os4-")
        hl_file = tmp / "state" / "HARDLOCK.json"
        hl_file.parent.mkdir(parents=True)
        bak_dir = tmp / "backups"

        # 1. Default / --check on drifted config -> RC=2, zero writes.
        r_chk = subprocess.run(
            [py, str(script_path), "--check", "--mas-url", base_url],
            capture_output=True, text=True, check=False,
        )
        check("未修改前 --check 退出码为 2（待修改）", r_chk.returncode, 2)
        chk_out = json.loads(r_chk.stdout)
        check("未修改前检出全部 8 个漂移字段", len(chk_out["diffs"]), 8)
        check("--check 期间零写入 API",
              any(p == "/api/scripts/user/update" for p, _ in state["calls"]), False)

        # 2. --apply under HARDLOCK.json -> RC=4, ZERO HTTP calls!
        from ark_relay.features import hardlock as hl
        valid_rel = {
            "release": {
                "problems": [
                    {"ledger_id": x, "problem": "p", "fix": "f", "test": "t", "evidence": "/e", "rc": 0}
                    for x in hl.LEDGERS["relay"]
                ],
                "unresolved": 0,
                "confirmed_root_cured": True,
                "fixed_by": ["fixer-1"],
                "main_sessions": ["main-1"],
                "verifier": {
                    "agent_id": "verifier-9",
                    "question": hl.QUESTION,
                    "verdict": hl.VERDICT,
                    "transcript": "/t",
                },
            }
        }
        state["calls"].clear()
        hl_file.write_text(json.dumps({"locked": True, "reason": "11-26 硬锁"}), encoding="utf-8")
        r_lk = subprocess.run(
            [py, str(script_path), "--apply", "--mas-url", base_url,
             "--hardlock", str(hl_file), "--backup-dir", str(bak_dir)],
            capture_output=True, text=True, check=False,
        )
        check("HARDLOCK 锁态 --apply 退出码为 4", r_lk.returncode, 4)
        check("HARDLOCK 锁态零 API 请求", len(state["calls"]), 0)
        check("HARDLOCK 锁态不建备份", bak_dir.exists(), False)

        # 2b. Deleting HARDLOCK.json while state.json holds sticky mark -> STILL RC=4!
        hl_file.unlink()
        r_sticky = subprocess.run(
            [py, str(script_path), "--apply", "--mas-url", base_url,
             "--hardlock", str(hl_file), "--backup-dir", str(bak_dir)],
            capture_output=True, text=True, check=False,
        )
        check("删掉 HARDLOCK.json 保留 state.json 粘性锁仍拒写 RC=4", r_sticky.returncode, 4)
        check("粘性锁态零 API 请求", len(state["calls"]), 0)

        # 2c. Forged {"locked": false} and {"unlocked": true} -> STILL RC=4!
        for fake_name, fake_body in (("locked=false", {"locked": False}), ("unlocked=true", {"unlocked": True})):
            hl_file.write_text(json.dumps(fake_body), encoding="utf-8")
            r_fake = subprocess.run(
                [py, str(script_path), "--apply", "--mas-url", base_url,
                 "--hardlock", str(hl_file), "--backup-dir", str(bak_dir)],
                capture_output=True, text=True, check=False,
            )
            check(f"伪造 {fake_name} 仍拒写 RC=4", r_fake.returncode, 4)
            check(f"伪造 {fake_name} 零 API 请求", len(state["calls"]), 0)

        # 3. Corrupt HARDLOCK.json -> fail-closed RC=4, zero calls.
        hl_file.write_text("not-json", encoding="utf-8")
        r_bad = subprocess.run(
            [py, str(script_path), "--apply", "--mas-url", base_url,
             "--hardlock", str(hl_file), "--backup-dir", str(bak_dir)],
            capture_output=True, text=True, check=False,
        )
        check("损坏 HARDLOCK.json 按锁拒写 RC=4", r_bad.returncode, 4)
        check("损坏 HARDLOCK.json 零 API 请求", len(state["calls"]), 0)

        # 4. Valid release unlocks --apply -> RC=0, backup written, all 8 fields written & read-back verified!
        hl_file.write_text(json.dumps(valid_rel, ensure_ascii=False), encoding="utf-8")
        r_app = subprocess.run(
            [py, str(script_path), "--apply", "--mas-url", base_url,
             "--hardlock", str(hl_file), "--backup-dir", str(bak_dir)],
            capture_output=True, text=True, check=False,
        )
        check("解封后 --apply 退出码为 0", r_app.returncode, 0)
        app_out = json.loads(r_app.stdout)
        check("解封后回读核验 8 字段全部到位", app_out["verified_fields"], 8)
        check("写入值精确为 OS-4 与 MedicineNumb=999 等 8 项",
              (state["user"]["Stage"]["StageMode"],
               state["user"]["Stage"]["Stage"],
               state["user"]["Stage"]["Stage_1"],
               state["user"]["Stage"]["Stage_2"],
               state["user"]["Stage"]["Stage_3"],
               state["user"]["Stage"]["MedicineNumb"],
               state["user"]["Task"]["IfFight"],
               state["user"]["Task"]["IfActivityFirst"]),
              ("Fixed", "OS-4", "-", "-", "-", 999, True, False))
        bak_path = Path(app_out["backup"])
        check("备份文件已落盘且保留修改前原值",
              bak_path.is_file() and json.loads(bak_path.read_text(encoding="utf-8"))["before"]["Stage"]["Stage"] == "1-7",
              True)

        # 5. Re-running --check now -> RC=0!
        r_chk2 = subprocess.run(
            [py, str(script_path), "--mas-url", base_url],
            capture_output=True, text=True, check=False,
        )
        check("修改后默认只读模式退出码为 0（已到位）", r_chk2.returncode, 0)

        # 6. Simulated silent API drop on MedicineNumb -> read-back catches it and exits 1!
        state["user"]["Stage"]["MedicineNumb"] = 0
        state["drop_medicine"] = True
        r_mismatch = subprocess.run(
            [py, str(script_path), "--apply", "--mas-url", base_url,
             "--hardlock", str(hl_file), "--backup-dir", str(bak_dir)],
            capture_output=True, text=True, check=False,
        )
        check("回读发现字段未生效时 --apply 退出码为 1", r_mismatch.returncode, 1)
    finally:
        srv.shutdown()
        srv.server_close()

    # Exercise module imports directly as well (ensures deadcode coverage).
    sys.path.insert(0, str(REPO / "scripts" / "windows"))
    import set_maa_os4_medicine999 as mod
    check("TARGET_FIELDS 包含精确 8 项", len(mod.TARGET_FIELDS), 8)
    check("Stage 目标为 OS-4（非 GS-4）", mod.TARGET_FIELDS["Stage.Stage"], "OS-4")
    check("diff_target 可直接调用", mod.diff_target(state["user"]) != {}, True)
    check("check_hardlock 缺省锁文件返回空", mod.check_hardlock(tmp / "no_lock.json", explicit=True), "")
    check("run_check/run_apply 可导入", (callable(mod.run_check), callable(mod.run_apply)), (True, True))


def _part_engine_tick_flush_and_dual_lock_transition():
    """Real entry points: Engine.tick() drains friend-events-queue.json on unlock/recovery,
    and relay-unlocked + wechat-locked NEVER marks unsent notices as permanently deduplicated."""
    import os
    import time
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import ak_activity, friend_events, hardlock as hl, phone, report

    def _valid_release(kind: str) -> dict:
        return {
            "release": {
                "problems": [
                    {"ledger_id": x, "problem": "p", "fix": "f", "test": "t", "evidence": "/e", "rc": 0}
                    for x in hl.LEDGERS[kind]
                ],
                "unresolved": 0,
                "confirmed_root_cured": True,
                "fixed_by": ["fixer-1"],
                "main_sessions": ["main-1"],
                "verifier": {
                    "agent_id": "verifier-9",
                    "question": hl.QUESTION,
                    "verdict": hl.VERDICT,
                    "transcript": "/t",
                },
            }
        }

    received: list[dict] = []

    class _Receiver(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(n).decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, _fmt, *_args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/friend-notify"

    old_url = os.environ.get("ARK_FRIEND_NOTIFY_URL")
    try:
        # 1. Dual-lock transition: relay UNLOCKED + wechat LOCKED -> 0 sent & 0 dedup-marked;
        #    once wechat unlocks -> all 3 paths reliably deliver + enqueue + Engine.tick() drains!
        tmp = tmpdir("dual-lock-trans-")
        notifier = _FakeNotifier()
        eng = _make_engine(tmp, notifier)
        sd = eng.cfg.state_dir
        now = datetime.now(tz=SERVER_TZ)
        # 按游戏机北京时区 SERVER_TZ 取今日日期，避免日本 00:00–00:59 跨日时与 phone.due_notice 差一天
        today = now.date()

        # Seed all 3 triggers: Arknights open activity, <=5d monthcard, tomorrow banner.
        cache_path = eng.cfg.maa_dir / "cache" / "gui" / "StageActivityV2.json"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({
            "Official": {
                "sideStoryStage": {
                    "act_dual_lock": {
                        "Activity": {
                            "Tip": "SideStory「双锁过渡测试活动」",
                            "StageName": "双锁过渡测试活动",
                            "UtcStartTime": (now - timedelta(hours=1)).strftime("%Y/%m/%d %H:%M:%S"),
                            "UtcExpireTime": (now + timedelta(days=5)).strftime("%Y/%m/%d %H:%M:%S"),
                            "TimeZone": 8,
                        }
                    }
                }
            }
        }, ensure_ascii=False), encoding="utf-8")
        phone.apply(sd, {"game": "明日方舟", "left": 2}, today=today)
        tomorrow_noon = (now + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        nxt = {"明日方舟": (tomorrow_noon, "测试新干员")}
        banner_key = f"明日方舟-{tomorrow_noon:%Y%m%d%H%M}"

        # Put HARDLOCK_WECHAT.json active (relay itself is unlocked!).
        (sd / "HARDLOCK_WECHAT.json").write_text(json.dumps({"locked_at": "test"}), encoding="utf-8")
        check("双锁过渡态：relay 未锁、wechat 锁定", (hl.active(sd, "relay"), hl.active(sd, "wechat")), (False, True))

        os.environ["ARK_FRIEND_NOTIFY_URL"] = url
        eng.tick()
        report._announce_banners(eng, now, nxt)
        check("wechat 锁态：群消息/月卡/卡池均 0 推送", (len(notifier.group_msgs), len(notifier.sent_msgs)), (0, 0))
        check("wechat 锁态：明日方舟活动未被误标已通知",
              ak_activity.already_notified(eng.state.store, ak_activity.AkActivity(
                  activity_id="act_dual_lock", name="双锁过渡测试活动", kind="sideStoryStage",
                  start=now - timedelta(hours=1), end=now + timedelta(days=5),
                  rerun=False, source="cache")),
              False)
        check("wechat 锁态：月卡未被误标今日已发", phone.due_notice(sd, today=today) is not None, True)
        check("wechat 锁态：明日新卡池未被误标已播报", eng.state.banner_announced(banner_key), False)
        check("wechat 锁态：Mac 好友接收端 0 到达", len(received), 0)

        # Also pre-seed queued events while Mac was offline/locked to test Engine.tick() flush.
        friend_events.emit_arknights_activity_open(
            sd, "act_prequeued", "🎉 明日方舟活动开启", "离线滞留活动", now=now, url=url, sync=True
        )
        friend_events.emit_endfield_essence_filler(
            sd, "2026-11-27/endfield/MaaEnd-dual-lock", ["甜美交易"], now=now, url=url, sync=True
        )
        q = friend_events.FriendEventQueue(sd)
        check("wechat 锁态入队事件留在本地队列且未外发", (len(q.pending()), len(received)), (2, 0))

        # Unlock HARDLOCK_WECHAT.json with valid W-01..W-03 release!
        (sd / "HARDLOCK_WECHAT.json").write_text(
            json.dumps(_valid_release("wechat"), ensure_ascii=False), encoding="utf-8"
        )
        check("wechat 合规解锁后状态为未锁", hl.active(sd, "wechat"), False)

        # Re-run real Engine.tick() + _announce_banners: all paths send AND Engine._flush_pending drains queue!
        eng.tick()
        report._announce_banners(eng, now, nxt)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (q.pending() or len(received) < 5):
            eng._flush_pending()
            time.sleep(0.05)

        check("wechat 解锁后：活动开启 + 新卡池均补发到群（2 条，基质切刷垫子不进群）", len(notifier.group_msgs), 2)
        check("wechat 解锁后：月卡提醒补发（1 条）且标记今日已发",
              (len(notifier.sent_msgs), phone.due_notice(sd, today=today) is None), (1, True))
        check("wechat 解锁后：明日新卡池标记已播报", eng.state.banner_announced(banner_key), True)
        check("Engine.tick() 自动排空 friend-events-queue.json", q.pending(), [])
        got_ids = {r["event_id"] for r in received}
        check("离线滞留事件 + 4 类事件全部经 HTTP 送达 Mac 好友接收端",
              "arknights_activity_open:act_prequeued" in got_ids
              and "arknights_activity_open:act_dual_lock" in got_ids
              and "endfield_essence_filler:2026-11-27/endfield/MaaEnd-dual-lock" in got_ids
              and any(i.startswith("monthcard_expiring_5d:明日方舟:") for i in got_ids)
              and any(i.startswith("next_day_new_banner:明日方舟:") for i in got_ids),
              True)
        check("送达事件全部发给 No1Urgot", all(r["recipient_wechat_id"] == "No1Urgot" for r in received), True)
    finally:
        if old_url is None:
            os.environ.pop("ARK_FRIEND_NOTIFY_URL", None)
        else:
            os.environ["ARK_FRIEND_NOTIFY_URL"] = old_url
        srv.shutdown()
        srv.server_close()


def _part_friend_events_concurrent_stress():
    """Concurrent emit(sync=False/True) + flush_pending(async_flush=True) share per-state_dir
    locks & single-flight drainer: 0 lost events, 0 duplicate deliveries, max 1 active drainer."""
    import time
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import friend_events

    tmp = tmpdir("friend-race-")
    sd = tmp / "state"
    sd.mkdir()
    now = datetime(2026, 11, 27, 9, 0, tzinfo=SERVER_TZ)

    delivered: list[str] = []
    errors: list[BaseException] = []
    state = {"active": 0, "max_active": 0}
    stat_lock = threading.Lock()

    def slow_post(ev: dict) -> tuple[str, str]:
        with stat_lock:
            state["active"] += 1
            if state["active"] > state["max_active"]:
                state["max_active"] = state["active"]
        try:
            time.sleep(0.004)
            with stat_lock:
                delivered.append(ev["event_id"])
            return "ok", ""
        finally:
            with stat_lock:
                state["active"] -= 1

    total = 24
    barrier = threading.Barrier(6)

    def producer(worker_id: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for j in range(4):
                idx = worker_id * 4 + j
                friend_events.emit_arknights_activity_open(
                    sd, f"race_{idx}", "🎉 明日方舟活动开启", f"并发事件 {idx}",
                    now=now, post=slow_post, sync=(j == 3),
                )
                friend_events.flush_pending(sd, post=slow_post, async_flush=True)
        except BaseException as exc:  # noqa: BLE001
            with stat_lock:
                errors.append(exc)

    threads = [threading.Thread(target=producer, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=15.0)

    # Drain any remaining coalesced background pass cleanly.
    q = friend_events.FriendEventQueue(sd, post=slow_post)
    q.flush()

    check("并发压测零异常", errors, [])
    check("同一 state_dir 并发排空严格单飞（max_active == 1）", state["max_active"], 1)
    check("全部 24 条事件精确送达 1 次、零丢失零重复",
          (len(delivered), len(set(delivered))), (total, total))
    check("并发压测后本地待发队列彻底清空", q.pending(), [])
    check("seen 去重记录完整保存 24 条且 JSON 完好", len(q.seen_ids()), total)


def _part_full_fields_1201():
    """12-01 用户：「自动发信不是这么简略的……信息严重缺失」。11:02 那条开池提醒只有游戏和
    时刻。群播报和送去 Mac 的好友事件都要带全：卡池名、UP、开启、结束（同一天几个池一个不丢）；
    活动名、复刻、起止；目标武器；月卡天数和到期日。取不到的明说，不悄悄省掉。"""
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import ak_activity, banners, friend_events, report
    from ark_relay.features import arknights  # after banners: it imports from banners

    # 1. 「明天开新卡池」：卡池来源记录（save_trace 刚写的那份）里有结束时刻、同日另一个池、鸣潮预告角色
    tmp = tmpdir("full-banner-")
    notifier = _FakeNotifier()
    eng = _make_engine(tmp, notifier)
    bnow = datetime(2026, 12, 1, 10, 2)
    snap_dir = eng.cfg.state_dir / "banners"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "2026-12-01.json").write_text(json.dumps({
        "until": {"明日方舟": "2026-12-16 03:59"},
        "also": {"明日方舟": [["2026-12-02 12:00", "示例甲「常驻示例池」", "2026-12-16 03:59"]]},
        "notes": {"鸣潮": "官方已预告下一版新角色：示例乙、示例丙 · 3.9 版本更新维护 北京 12-02 06:00～11:00"},
    }, ensure_ascii=False), encoding="utf-8")
    nxt = {"明日方舟": (datetime(2026, 12, 2, 12, 0), "莫菲丝「惊奇幻想夜」"),
           "鸣潮": (datetime(2026, 12, 2, 11, 0), "3.9版本第一期")}
    report._announce_banners(eng, bnow, nxt)
    check("群播报发出 1 条", len(notifier.group_msgs), 1)
    title, body = notifier.group_msgs[0]
    check("标题游戏不重复", title, "🎴 明天开新卡池：鸣潮、明日方舟")
    want_group = (
        "鸣潮：\n卡池：3.9版本第一期\nUP：示例乙、示例丙（官方预告）\n开始：12-02 11:00（北京时间）\n结束：（结束时间未取到）\n\n"
        "明日方舟：\n卡池：惊奇幻想夜\nUP：莫菲丝\n开始：12-02 12:00（北京时间）\n结束：12-16 03:59（北京时间）\n\n"
        "明日方舟：\n卡池：常驻示例池\nUP：示例甲\n开始：12-02 12:00（北京时间）\n结束：12-16 03:59（北京时间）"
    )
    check("群播报采用统一竖排卡片（方舟两池＋鸣潮官方预告＋缺项明说未取到）", body, want_group)
    q = friend_events.FriendEventQueue(eng.cfg.state_dir)
    evs = {ev["game"]: ev for ev in q.pending()}
    check("好友事件每个游戏一条", sorted(evs), ["明日方舟", "鸣潮"])
    ak = evs["明日方舟"]["details"]["banners"]
    check("方舟好友事件带两个池的全字段",
          [(b["pool"], b["up"], b["start"], b["end"], b["missing"]) for b in ak],
          [("惊奇幻想夜", ["莫菲丝"], "2026-12-02 12:00", "2026-12-16 03:59", []),
           ("常驻示例池", ["示例甲"], "2026-12-02 12:00", "2026-12-16 03:59", [])])
    check("方舟好友事件正文采用统一竖排＋带🎴抬头且两个池都在",
          evs["明日方舟"]["text"],
          "🎴【明日新卡池提醒】明日方舟 明天开新卡池\n"
          "卡池：惊奇幻想夜\nUP：莫菲丝\n开始：12-02 12:00（北京时间）\n结束：12-16 03:59（北京时间）\n\n"
          "卡池：常驻示例池\nUP：示例甲\n开始：12-02 12:00（北京时间）\n结束：12-16 03:59（北京时间）")
    ww = evs["鸣潮"]["details"]["banners"][0]
    check("鸣潮好友事件：UP 来自官方预告，缺的写进 missing",
          (ww["up"], ww["up_from"], ww["end"], ww["missing"]),
          (["示例乙", "示例丙"], "官方预告", None, ["结束时间"]))

    # 2. 没有来源记录（旧调用）：照样发，缺的明说
    check("无来源记录：统一竖排明说卡池名与结束时间未取到",
          banners.group_notice([("终末地", datetime(2026, 12, 2, 12, 0), "示例丁")])[1],
          "卡池：（卡池名未取到）\nUP：示例丁\n开始：12-02 12:00（北京时间）\n结束：（结束时间未取到）")

    # 3. 方舟官网同一天发两个池：下一期取最早那个，另一个记进 trace.also
    real = (banners._ak_prts_rows, arknights.arknights_banner_posts)
    try:
        banners._ak_prts_rows = lambda tr: []
        arknights.arknights_banner_posts = lambda now: [
            (datetime(2026, 12, 2, 12, 0), "莫菲丝「惊奇幻想夜」", datetime(2026, 11, 28), datetime(2026, 12, 16, 3, 59), "1"),
            (datetime(2026, 12, 2, 12, 0), "示例甲「常驻示例池」", datetime(2026, 11, 28), datetime(2026, 12, 16, 3, 59), "2"),
            (datetime(2026, 12, 20, 12, 0), "示例戊「后面的池」", datetime(2026, 11, 28), datetime(2027, 1, 3, 3, 59), "3")]
        tr = banners.Trace.new()
        _debut, nx = arknights._arknights(datetime(2026, 12, 1, 10, 0), tr)
    finally:
        banners._ak_prts_rows, arknights.arknights_banner_posts = real
    check("下一期是 12-02 那个", nx, (datetime(2026, 12, 2, 12, 0), "示例甲「常驻示例池」"))
    check("同日另一个池记进 also，别的日子的不算",
          tr.also.get("明日方舟"),
          [(datetime(2026, 12, 2, 12, 0), "莫菲丝「惊奇幻想夜」", datetime(2026, 12, 16, 3, 59))])

    # 4. 明日方舟活动：群里和朋友共用同一套竖排正文（仅朋友前加 🎉【明日方舟活动开启】）
    act = ak_activity.AkActivity("act99", "示例活动", "支线活动", True,
                                 datetime(2026, 12, 1, 4, 0, tzinfo=SERVER_TZ), None, "官网公告")
    now = datetime(2026, 12, 1, 10, 0, tzinfo=SERVER_TZ)
    gbody = ak_activity.format_notice(act, now)[1]
    check("群里竖排明细并明说结束时间未取到",
          gbody,
          "支线活动（复刻）「示例活动」已开启。\n开始：12-01 04:00（北京时间）\n结束：（结束时间未取到）\n请留意调整刷图关卡与理智安排。")
    sent_ak: list[dict] = []
    friend_events.emit_arknights_activity_open(
        tmp / "state-ak", "act99", "🎉 明日方舟活动开启", gbody,
        now=now, details=ak_activity.friend_details(act),
        post=lambda ev: (sent_ak.append(ev) or ("ok", "")), sync=True,
    )
    check("朋友正文只多统一表情抬头，其余与群里逐字一致",
          sent_ak[0]["text"], f"{friend_events.FRIEND_HEADER_AK_ACTIVITY}{gbody}")
    check("活动 details 全字段",
          ak_activity.friend_details(act),
          {"name": "示例活动", "kind": "支线活动", "rerun": True, "start": "2026-12-01 04:00",
           "end": None, "source": "官网公告", "missing": ["结束时间"]})

    # 5. 月卡 / 基质：details 带天数到期日、目标武器；缺的进 missing
    sd = tmp / "state2"
    sd.mkdir()
    sent: list[dict] = []
    post = lambda ev: (sent.append(ev) or ("ok", ""))  # noqa: E731
    friend_events.emit_monthcard_expiring(sd, "鸣潮", 2, "2026-12-03", now=now, post=post, sync=True)
    check("月卡 details", sent[-1]["details"],
          {"days_left": 2, "last_claim_date": "2026-12-03", "expire_date": "2026-12-03", "missing": []})
    friend_events.emit_endfield_essence_filler(sd, "r1", ["示例武器"], now=now, post=post, sync=True)
    check("基质 details 带武器", sent[-1]["details"], {"weapons": ["示例武器"], "missing": []})
    friend_events.emit_endfield_essence_filler(sd, "r2", [], now=now, post=post, sync=True)
    check("基质武器没读到写进 missing", sent[-1]["details"], {"weapons": [], "missing": ["目标武器"]})
    check("日报那行也明说武器名没读到", "武器名没读到" in texts.essence_filler_on([]), True)
    try:
        friend_events.build_event(event_id="x", category="monthcard_expiring_5d", game="鸣潮", days_left=1,
                                  title="💳 月卡快到期", text="t", details={"x": object()})
        refused = False
    except ValueError:
        refused = True
    check("details 不是纯数据就拒", refused, True)

    # 6. 自动采集补跑告警开头点明游戏、首趟记录、补跑起止
    head = texts.collect_retry_head("2026-11-23/endfield/MaaEnd-05-18-15", "11-23 11:40（东京 12:40）",
                                    "11-23 11:53（东京 12:53）")
    check("采集补跑告警有游戏、记录、时刻",
          head, "终末地自动采集：2026-11-23/endfield/MaaEnd-05-18-15 那一趟有路线没走通；"
                "北京 11-23 11:40（东京 12:40）开始补跑，11-23 11:53（东京 12:53）补完。")
    check("采集补跑开头是人话", texts.plain(head), [])


def _part_multipool_ef_ww_1201():
    """12-01 BACKLOG：终末地、鸣潮同一天开几个新池只播一个。方舟上午已用 Trace.also 补好；
    这里两家照同一个结构：同日另开的池子进 trace.also，群播报、日报、好友事件 details.banners[]
    一个不丢。两家近期官方数据里没有同日两池，用照官方原文格式写的夹具。"""
    from ark_relay.features import banners, report
    from ark_relay.features import endfield, wuwa  # after banners: they import from banners

    def pipeline(game, now, rows, nxt, tr):
        """日报那一段、来源记录、群播报和好友事件，按 _compose_daily 的顺序走一遍。"""
        tmp = tmpdir(f"multipool-{game}-")
        notifier = _FakeNotifier()
        eng = _make_engine(tmp, notifier)
        text = banners.render(rows, now, {game: nxt}, {}, tr)
        banners.save_trace(eng.cfg.state_dir, now, text, tr)
        report._announce_banners(eng, now, {game: nxt})
        evs = friend_events.FriendEventQueue(eng.cfg.state_dir).pending()
        return text, notifier.group_msgs, evs

    # ── 终末地：版本更新说明写了同一时刻开的两个新干员池（另一个复刻池同日开，不算新池）
    from ark_relay.features import friend_events
    t0 = datetime(2026, 12, 16, 12, 0)
    pools_n = [("示例甲", "甲之池", t0, True), ("示例乙", "乙之池", t0, True),
               ("洛茜", "绯红瑰宝", t0, False), ("示例丁", "丁之池", datetime(2026, 12, 30, 12, 0), True)]
    ends_n = {("示例甲", "甲之池"): datetime(2027, 1, 6, 11, 59), ("示例乙", "乙之池"): datetime(2027, 1, 6, 11, 59)}

    class Off:
        cms_posts: list = []
        cms_rows: list = []
        brief = None
        brief_err = None

    def run_ef(now, pools, ends, off):
        real = (endfield._ef_bulletin, endfield.endfield_pools_from_notice, banners.endfield_pool_ends,
                endfield._EfOfficial.read)
        endfield._ef_bulletin = lambda: ("<p>版本更新说明</p>", [(n, p) for n, p, _w, d in pools if d], True)
        endfield.endfield_pools_from_notice = lambda html: pools
        banners.endfield_pool_ends = lambda html: ends
        endfield._EfOfficial.read = classmethod(lambda cls, tr: off)
        tr = banners.Trace.new()
        try:
            got, nx = endfield._endfield(None, lambda path: {"data": {"list": []}}, now, trace=tr)
        finally:
            (endfield._ef_bulletin, endfield.endfield_pools_from_notice, banners.endfield_pool_ends,
             endfield._EfOfficial.read) = real
        return got, nx, tr

    now = datetime(2026, 12, 15, 10, 2)
    got, nx, tr = run_ef(now, pools_n, ends_n, Off())
    check("终末地下一期：同一时刻的第一个", nx, (t0, "示例甲「甲之池」"))
    check("终末地同日另一个新池进 also（复刻池、别的日子的不算）",
          tr.also.get("终末地"), [(t0, "示例乙「乙之池」", datetime(2027, 1, 6, 11, 59))])
    text, msgs, evs = pipeline("终末地", now, got, nx, tr)
    check("终末地日报两行下期，各带卡池名、UP、开、结束",
          [ln for ln in text.splitlines() if ln.startswith("· 下期") and "官方未公告" not in ln],
          ["· 下期：甲之池 · 示例甲 · 北京 12-16 12:00 开 · 01-06 11:59 结束",
           "· 下期：乙之池 · 示例乙 · 北京 12-16 12:00 开 · 01-06 11:59 结束"])
    check("终末地日报没扣下任何一行", tr.withheld, [])
    want_ef_body = (
        "卡池：甲之池\nUP：示例甲\n开始：12-16 12:00（北京时间）\n结束：01-06 11:59（北京时间）\n\n"
        "卡池：乙之池\nUP：示例乙\n开始：12-16 12:00（北京时间）\n结束：01-06 11:59（北京时间）"
    )
    check("终末地群播报采用统一竖排卡片", (len(msgs), msgs[0][1] if msgs else None), (1, want_ef_body))
    check("终末地好友正文与群播报逐字一致（仅前置🎴抬头）",
          evs[0]["text"], f"🎴【明日新卡池提醒】终末地 明天开新卡池\n{want_ef_body}")
    check("终末地好友事件 details.banners 两个池全字段",
          [(b["pool"], b["up"], b["start"], b["end"], b["missing"]) for e in evs for b in e["details"]["banners"]],
          [("甲之池", ["示例甲"], "2026-12-16 12:00", "2027-01-06 11:59", []),
           ("乙之池", ["示例乙"], "2026-12-16 12:00", "2027-01-06 11:59", [])])

    # 只有新版本导览给了下一版（公告、寻访说明都还没出）：导览里同一时刻的两个也都出来
    class OffBrief(Off):
        brief = ("示例版本", [
            {"who": "示例甲「甲之池」", "open": t0, "listed": t0, "close": datetime(2027, 1, 6, 11, 59), "after_update": False},
            {"who": "示例乙「乙之池」", "open": t0, "listed": t0, "close": None, "after_update": False}])
    _got, nx, tr = run_ef(now, [], {}, OffBrief())
    check("导览给的下一期", nx, (t0, "示例甲「甲之池」"))
    check("导览同时刻另一池进 also，没写结束就是 None",
          tr.also.get("终末地"), [(t0, "示例乙「乙之池」", None)])

    # ── 鸣潮：版本说明下半两个新角色，各有自己的卡池
    span = "活动时间✦ {a} ~ 2027年1月7日09:59（服务器时间）"

    def rec(pool, char, start):
        return {"tabTitle": f"[{pool}]\n角色活动唤取",
                "content": f"<p>活动期间， 5星角色「{char}」，4星角色「釉瑚」 唤取概率限时提升！</p>"
                           f"<p>✦{span.format(a=start)}</p>"}
    first_half = {"tabTitle": "[甲之歌]\n角色活动唤取",
                  "content": "<p>活动期间， 5星角色「示例甲」 唤取概率限时提升！</p>"
                             "<p>✦活动时间✦ 3.9版本更新后 ~ 2026年12月20日09:59（服务器时间）</p>"}
    body = ("<p>全新角色✦ 5星共鸣者「示例甲」 ※可通过[甲之歌]角色活动唤取获得。"
            " 5星共鸣者「示例乙」 ※可通过[乙之歌]角色活动唤取获得。"
            " 5星共鸣者「示例丙」 ※可通过[丙之歌]角色活动唤取获得。 ✦全新武器✦</p>")

    def run_ww(now, recommend):
        notice = {"game": [{"tabTitle": "「示例」\n3.9版本内容说明", "content": body}], "recommend": recommend}
        running = [banners.Banner("鸣潮", "甲之歌", ("示例甲",), datetime(2026, 11, 30, 11, 0),
                                  datetime(2026, 12, 20, 9, 59, 59))]

        def js(url, *a, **k):
            if url == wuwa._WW_NOTICE:
                return notice
            if url.endswith("/wiki/core/homepage/getPage"):
                return {}
            raise OSError(f"offline: {url}")

        def text(url, *a, **k):
            if url == wuwa._WW_SITE_ARTICLES:
                return "[]"         # no maintenance post: none is due
            raise OSError(f"offline: {url}")
        real = (banners._json, banners._text, banners.parse_wuwa)
        banners._json, banners._text, banners.parse_wuwa = js, text, (lambda home, name_of: running)
        tr = banners.Trace.new()
        try:
            got, nx = wuwa._wuwa(now, {}, tr, None, lambda *a: {"data": {"list": []}}, lambda *a: {})
        finally:
            banners._json, banners._text, banners.parse_wuwa = real
        return got, nx, tr

    now = datetime(2026, 12, 19, 10, 2)
    t1 = datetime(2026, 12, 20, 10, 0)
    got, nx, tr = run_ww(now, [first_half, rec("乙之歌", "示例乙", "2026年12月20日10:00"),
                               rec("丙之歌", "示例丙", "2026年12月20日10:00")])
    check("鸣潮下一期只写第一个（不再把两个池拼成一个）", nx, (t1, "示例乙「乙之歌」"))
    check("鸣潮同日另一池进 also，开、结束取它自己的唤取公告",
          tr.also.get("鸣潮"), [(t1, "示例丙「丙之歌」", datetime(2027, 1, 7, 9, 59, 59))])
    text, msgs, evs = pipeline("鸣潮", now, got, nx, tr)
    check("鸣潮日报两行下期",
          [ln for ln in text.splitlines() if ln.startswith("· 下期") and "官方未公告" not in ln],
          ["· 下期：乙之歌 · 示例乙 · 北京 12-20 10:00 开 · 01-07 09:59 结束",
           "· 下期：丙之歌 · 示例丙 · 北京 12-20 10:00 开 · 01-07 09:59 结束"])
    check("鸣潮日报没扣下任何一行", tr.withheld, [])
    want_ww_body = (
        "卡池：乙之歌\nUP：示例乙\n开始：12-20 10:00（北京时间）\n结束：01-07 09:59（北京时间）\n\n"
        "卡池：丙之歌\nUP：示例丙\n开始：12-20 10:00（北京时间）\n结束：01-07 09:59（北京时间）"
    )
    check("鸣潮群播报采用统一竖排卡片", (len(msgs), msgs[0][1] if msgs else None), (1, want_ww_body))
    check("鸣潮好友正文与群播报逐字一致（仅前置🎴抬头）",
          evs[0]["text"], f"🎴【明日新卡池提醒】鸣潮 明天开新卡池\n{want_ww_body}")
    check("鸣潮好友事件 details.banners 两个池全字段",
          [(b["pool"], b["up"], b["start"], b["end"], b["missing"]) for e in evs for b in e["details"]["banners"]],
          [("乙之歌", ["示例乙"], "2026-12-20 10:00", "2027-01-07 09:59", []),
           ("丙之歌", ["示例丙"], "2026-12-20 10:00", "2027-01-07 09:59", [])])

    # 第二个池的唤取公告还没发：按版本说明它和第一个同半开，开、结束跟第一个
    _got, nx, tr = run_ww(now, [first_half, rec("乙之歌", "示例乙", "2026年12月20日10:00")])
    check("没自己公告的同半池跟第一个同开同止",
          (nx, tr.also.get("鸣潮")),
          ((t1, "示例乙「乙之歌」"), [(t1, "示例丙「丙之歌」", datetime(2027, 1, 7, 9, 59, 59))]))
    # 自己公告写的是别的日子：不算这次开池
    _got, nx, tr = run_ww(now, [first_half, rec("乙之歌", "示例乙", "2026年12月20日10:00"),
                                rec("丙之歌", "示例丙", "2026年12月27日10:00")])
    check("别的日子开的不进 also", (nx, tr.also.get("鸣潮")), ((t1, "示例乙「乙之歌」"), None))


def _part_expired_stage_fallback_and_restore_1203():
    """Expired Arknights event stage auto-reverts to 1-7 + MedicineNumb=0, stagegate rejects it,
    and dated MAA Task.IfFight=False auto-restores to True the following Beijing day."""
    import logging
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import ak_activity, commands, modes, stagegate

    tmp = tmpdir("expired-stage-1203-")
    notifier = _FakeNotifier()
    eng = _make_engine(tmp, notifier)
    maa_dir = eng.cfg.maa_dir
    automas_dir = eng.cfg.automas_dir
    (maa_dir / "cache" / "gui").mkdir(parents=True, exist_ok=True)
    (maa_dir / "resource" / "tasks").mkdir(parents=True, exist_ok=True)
    (maa_dir / "resource" / "tasks" / "tasks.json").write_text(
        json.dumps({"OS-4": {}, "OS-5": {}, "XX-8": {}, "1-7": {}, "Episode1": {}}),
        encoding="utf-8",
    )

    stage_act = {
        "Official": {
            "sideStoryStage": {
                "SSReopen": {
                    "Activity": {
                        "Tip": "SideStory「雪山降临1101」复刻",
                        "StageName": "雪山降临1101",
                        "UtcStartTime": "2026/11/22 04:00:00",
                        "UtcExpireTime": "2026/12/02 03:59:59",
                        "TimeZone": 8,
                    },
                    "Stages": [
                        {"Display": "SSReopen-OS", "Value": "SSReopen-OS"},
                        {"Display": "OS-4", "Value": "OS-4"},
                        {"Display": "OS-5", "Value": "OS-5"},
                    ],
                },
                "actFuture": {
                    "Activity": {
                        "Tip": "SideStory「未来活动」",
                        "StageName": "未来活动",
                        "UtcStartTime": "2026/12/01 16:00:00",
                        "UtcExpireTime": "2026/12/15 03:59:59",
                        "TimeZone": 8,
                    },
                    "Stages": [{"Display": "FT-6", "Value": "FT-6"}],
                },
            }
        }
    }
    (maa_dir / "cache" / "gui" / "StageActivityV2.json").write_text(
        json.dumps(stage_act, ensure_ascii=False), encoding="utf-8",
    )

    user_state = {
        "Info": {"Name": "arknights", "Status": True, "RemainedDay": 10},
        "Stage": {
            "StageMode": "Fixed",
            "Stage": "OS-4",
            "Stage_1": "OS-5",
            "Stage_2": "-",
            "Stage_3": "-",
            "MedicineNumb": 999,
        },
        "Task": {"IfFight": True, "IfActivityFirst": False},
    }
    script_cfg = {
        "instances": [{"uid": "sid-maa", "type": "MaaConfig"}],
        "sid-maa": {
            "Info": {"Name": "MAA", "Path": str(maa_dir)},
            "Data": {"LastProxyDate": "2026-12-03"},
            "UserData": {"uid-1": user_state},
        },
    }
    (automas_dir / "config" / "ScriptConfig.json").write_text(
        json.dumps(script_cfg, ensure_ascii=False), encoding="utf-8",
    )

    # Stateful fake AUTO-MAS backend API for real commands.apply_for_cfg execution
    def _deep_merge(dst: dict, src: dict) -> None:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                _deep_merge(dst[k], v)
            else:
                dst[k] = v

    api_fails = [False]
    orig_mas = commands._mas
    orig_live = stagegate._live_maa_users

    def fake_mas(path: str, body=None, timeout=10):
        if api_fails[0] and "/update" in path:
            return {"status": "error", "code": 500, "message": "模拟正在运行, 无法更新配置项"}
        if path == "/api/scripts/get":
            return {"data": {"sid-maa": {"Info": {"Name": "MAA", "Path": str(maa_dir)}}}}
        if path == "/api/scripts/user/get":
            return {"data": {"uid-1": user_state}}
        if path == "/api/scripts/user/update":
            _deep_merge(user_state, (body or {}).get("data") or {})
            return {"status": "success", "code": 200}
        raise AssertionError(f"unexpected _mas path: {path}")

    commands._mas = fake_mas
    stagegate._live_maa_users = lambda mas_get=None: [user_state]
    try:
        t_after = datetime(2026, 12, 2, 8, 46, tzinfo=SERVER_TZ)
        # 1. Stagegate rejects expired OS-4 even though OS-4 exists in MAA resource/tasks
        v, st, why = stagegate.run_verdict(automas_dir, maa_dir, t_after, [], state_dir=eng.cfg.state_dir)
        check("stagegate rejects expired OS-4 despite task key present",
              (v, st, "已于 12-02 03:59 结束" in why), (stagegate.NO, "OS-4", True))

        # 2. Permanent / active / unknown stages are never touched
        check("is_candidate_event_stage excludes permanent/mainline",
              [ak_activity.is_candidate_event_stage(x) for x in ("1-7", "CE-6", "LS-6", "14-21-Hard", "PR-A-2", "OS-4", "XX-8")],
              [False, False, False, False, False, True, True])
        check("active FT-6 is not expired",
              ak_activity.expired_stage_info("FT-6", automas_dir, maa_dir=maa_dir, state_dir=eng.cfg.state_dir, now=t_after),
              None)
        check("unknown XX-8 is not expired",
              ak_activity.expired_stage_info("XX-8", automas_dir, maa_dir=maa_dir, state_dir=eng.cfg.state_dir, now=t_after),
              None)

        # 3. fallback_expired_stage reverts OS-4 -> 1-7, MedicineNumb -> 0, OS-5 -> "-", sends info notice
        ok, detail = ak_activity.fallback_expired_stage(eng.cfg, notifier, now=t_after)
        check("fallback_expired_stage succeeds and updates all fields",
              (ok, user_state["Stage"]["Stage"], user_state["Stage"]["MedicineNumb"], user_state["Stage"]["Stage_1"]),
              (True, "1-7", 0, "-"))
        check("info notification sent once", [t for t, _b in notifier.sent_msgs], ["🔁 活动结束已切回 1-7"])
        check("subsequent call is no-op once reverted to 1-7",
              ak_activity.fallback_expired_stage(eng.cfg, notifier, now=t_after), (False, ""))

        # 4. Persisted ak_activity_stages cache detects expired OS-4 even after StageActivityV2.json rotates
        (maa_dir / "cache" / "gui" / "StageActivityV2.json").write_text(
            json.dumps({"Official": {"sideStoryStage": {}}}, ensure_ascii=False), encoding="utf-8",
        )
        exp_cached = ak_activity.expired_stage_info("OS-4", automas_dir, maa_dir=maa_dir, state_dir=eng.cfg.state_dir, now=t_after)
        check("cache retains OS-4 expiry after StageActivityV2.json rotates",
              (exp_cached or {}).get("name"), "雪山降临1101")

        # 5. Failure to write logs WARNING (never silenced)
        user_state["Stage"]["Stage"] = "OS-4"
        user_state["Stage"]["MedicineNumb"] = 999
        api_fails[0] = True
        warn_recs = []

        class _W(logging.Handler):
            def __init__(self):
                super().__init__(logging.WARNING)
            def emit(self, r):
                warn_recs.append(r.getMessage())

        wh = _W()
        ak_activity.log.addHandler(wh)
        try:
            ok_fail, _ = ak_activity.fallback_expired_stage(eng.cfg, notifier, now=t_after)
        finally:
            ak_activity.log.removeHandler(wh)
        check("failed fallback logs WARNING and returns False", (ok_fail, len(warn_recs) >= 1), (False, True))
        api_fails[0] = False

        # 6. Temporary Task.IfFight=False with restore_after_day="2026-12-03"
        bad_ok, _ = commands.apply_for_cfg(eng.cfg, {
            "action": "set_config", "script": "MAA", "path": "Task.IfFight",
            "value": False, "restore_after_day": "not-a-date", "confirmed": True,
        })
        check("bad restore_after_day refused without touching IfFight",
              (bad_ok, user_state["Task"]["IfFight"]), (False, True))

        ok_off, msg_off = commands.apply_for_cfg(eng.cfg, {
            "action": "set_config", "script": "MAA", "path": "Task.IfFight",
            "value": False, "restore_after_day": "2026-12-03", "confirmed": True,
        })
        check("dated Task.IfFight=False persists restore_after_day and turns fight off",
              (ok_off, user_state["Task"]["IfFight"], modes.maa_fight_restore_after(eng.cfg.state_dir), "2026-12-03" in msg_off),
              (True, False, "2026-12-03", True))

        # Still same day (2026-12-03 21:00): stays OFF
        r_same, _ = modes.maybe_restore_maa_fight(eng.cfg, now=datetime(2026, 12, 3, 21, 0, tzinfo=SERVER_TZ))
        check("does not restore on restore_after_day itself",
              (r_same, user_state["Task"]["IfFight"], modes.maa_fight_restore_after(eng.cfg.state_dir)),
              (False, False, "2026-12-03"))

        # Next day (2026-12-04 08:45): auto-restores to True and clears marker
        r_next, _ = modes.maybe_restore_maa_fight(eng.cfg, now=datetime(2026, 12, 4, 8, 45, tzinfo=SERVER_TZ))
        check("auto-restores Task.IfFight=True the next Beijing day and clears marker",
              (r_next, user_state["Task"]["IfFight"], modes.maa_fight_restore_after(eng.cfg.state_dir)),
              (True, True, ""))
        _ = plan, StateStore
    finally:
        commands._mas = orig_mas
        stagegate._live_maa_users = orig_live


def _part_sidestory_early_stage_autonav_and_expiry_1203():
    """DS-2 style early SideStory stage auto-generates navigation tasks without
    overwriting official keys, rejects absent/unlisted stages, and still triggers
    expiry fallback back to 1-7 + MedicineNumb=0 via prefix matching & cache.
    """
    from ark_relay.core.config import Config, SERVER_TZ
    from ark_relay.features import ak_activity, commands, stagegate

    tmp = tmpdir("sidestory-early-1203-")
    notifier = _FakeNotifier()
    eng = _make_engine(tmp, notifier)
    maa_dir = eng.cfg.maa_dir
    automas_dir = eng.cfg.automas_dir
    (maa_dir / "cache" / "gui").mkdir(parents=True, exist_ok=True)
    (maa_dir / "cache" / "resource" / "tasks").mkdir(parents=True, exist_ok=True)
    (maa_dir / "resource" / "tasks" / "Stages").mkdir(parents=True, exist_ok=True)
    (maa_dir / "resource" / "tasks" / "tasks.json").write_text(
        json.dumps({"1-7": {}, "Episode1": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (maa_dir / "cache" / "resource" / "tasks" / "tasks.json").write_text(
        json.dumps({
            "DS-6": {"algorithm": "JustReturn", "sub": ["DS-6@DS-OpenOpt"]},
            "DS-7": {},
            "DS-8": {},
            "DS-OpenOpt": {},
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (maa_dir / "resource" / "stages.json").write_text(
        json.dumps([
            {"stageId": "act56side_01", "code": "DS-1"},
            {"stageId": "act56side_02", "code": "DS-2"},
            {"stageId": "act56side_06", "code": "DS-6"},
            {"stageId": "zz_02", "code": "ZZ-2"},
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    stage_act = {
        "Official": {
            "sideStoryStage": {
                "DS": {
                    "Activity": {
                        "Tip": "SideStory「星星不愿入睡」",
                        "StageName": "星星不愿入睡",
                        "UtcStartTime": "2026/12/02 12:00:00",
                        "UtcExpireTime": "2026/12/16 03:59:59",
                        "TimeZone": 8,
                    },
                    "Stages": [
                        {"Display": "DS-8", "Value": "DS-8", "Drop": "31093"},
                        {"Display": "DS-7", "Value": "DS-7", "Drop": "31013"},
                        {"Display": "DS-6", "Value": "DS-6", "Drop": "30053"},
                    ],
                },
            }
        }
    }
    (maa_dir / "cache" / "gui" / "StageActivityV2.json").write_text(
        json.dumps(stage_act, ensure_ascii=False), encoding="utf-8",
    )

    stagegate._cache.update(sig=None, keys=None)
    stagegate._stages_cache.update(sig=None, codes=None)

    # 1. check() alone stays strictly read-only, while ensure_sidestory_stage_task populates DS-2 & StageActivityV2
    sa_path = maa_dir / "cache" / "gui" / "StageActivityV2.json"
    v_before, _ = stagegate.check("DS-2", maa_dir)
    check("check() stays read-only before ensure runs", v_before, stagegate.NO)

    t_mid = datetime(2026, 12, 3, 21, 25, tzinfo=SERVER_TZ)
    created, target_str = stagegate.ensure_sidestory_stage_task("DS-2", maa_dir, now=t_mid)
    v_after, why_after = stagegate.check("DS-2", maa_dir)
    custom_data = json.loads(Path(target_str).read_text(encoding="utf-8"))
    sa_after = json.loads(sa_path.read_text(encoding="utf-8"))
    ds_values = [s.get("Value") for s in sa_after["Official"]["sideStoryStage"]["DS"]["Stages"]]
    check("ensure creates DS-2 nav + adds DS-2 to active StageActivityV2 without dropping DS-6..8",
          (created, v_after, why_after, "DS-2" in custom_data, "DS-2@SideStoryStage" in custom_data, ds_values),
          (True, stagegate.YES, "", True, True, ["DS-8", "DS-7", "DS-6", "DS-2"]))

    # Simulate MAA OTA overwriting StageActivityV2.json back to DS-6..8 while _ark_relay_stages.json stays intact
    sa_path.write_text(json.dumps(stage_act, ensure_ascii=False), encoding="utf-8")
    healed_sa, _ = stagegate.ensure_sidestory_stage_task("DS-2", maa_dir, now=t_mid)
    sa_healed_vals = [s.get("Value") for s in json.loads(sa_path.read_text(encoding="utf-8"))["Official"]["sideStoryStage"]["DS"]["Stages"]]
    check("ensure self-heals StageActivityV2 even when _ark_relay_stages.json already contains DS-2",
          (healed_sa, sa_healed_vals),
          (True, ["DS-8", "DS-7", "DS-6", "DS-2"]))

    # Expired DS group is never appended to StageActivityV2
    t_after_check = datetime(2026, 12, 16, 4, 5, tzinfo=SERVER_TZ)
    sa_path.write_text(json.dumps(stage_act, ensure_ascii=False), encoding="utf-8")
    stagegate._cache.update(sig=None, keys=None)
    exp_no, _ = stagegate.ensure_sidestory_stage_task("DS-2", maa_dir, now=t_after_check)
    sa_exp_vals = [s.get("Value") for s in json.loads(sa_path.read_text(encoding="utf-8"))["Official"]["sideStoryStage"]["DS"]["Stages"]]
    check("expired event group does not inject DS-2 into StageActivityV2",
          (exp_no, "DS-2" in sa_exp_vals),
          (False, False))

    # Re-apply during active window so subsequent checks see clean StageActivityV2 + nav
    stagegate.ensure_sidestory_stage_task("DS-2", maa_dir, now=t_mid)

    # 2. Refuses unlisted DS-99, missing ZZ-OpenOpt, and never overwrites official DS-6
    check("DS-99 absent from stages.json rejected",
          (stagegate.ensure_sidestory_stage_task("DS-99", maa_dir, now=t_mid)[0], stagegate.check("DS-99", maa_dir)[0]),
          (False, stagegate.NO))
    check("ZZ-2 missing ZZ-OpenOpt rejected",
          (stagegate.ensure_sidestory_stage_task("ZZ-2", maa_dir, now=t_mid)[0], stagegate.check("ZZ-2", maa_dir)[0]),
          (False, stagegate.NO))
    check("DS-6 already official is never written into _ark_relay_stages.json",
          (stagegate.ensure_sidestory_stage_task("DS-6", maa_dir, now=t_mid)[0], "DS-6" in json.loads(Path(target_str).read_text(encoding="utf-8"))),
          (False, False))

    # 3. commands.apply_for_cfg set_stage DS-1 (new) auto-generates and writes AUTO-MAS, and stagegate.step self-heals
    user_state = {
        "Info": {"Name": "arknights", "Status": True, "RemainedDay": 10},
        "Stage": {"StageMode": "Fixed", "Stage": "1-7", "Stage_1": "-", "Stage_2": "-", "Stage_3": "-", "MedicineNumb": 999},
        "Task": {"IfFight": True, "IfActivityFirst": False},
    }
    script_cfg = {
        "instances": [{"uid": "sid-maa", "type": "MaaConfig"}],
        "sid-maa": {
            "Info": {"Name": "MAA", "Path": str(maa_dir)},
            "Data": {"LastProxyDate": "2026-12-03"},
            "UserData": {"uid-1": user_state},
        },
        "QueueConfig": {},
    }
    (automas_dir / "config" / "ScriptConfig.json").write_text(
        json.dumps(script_cfg, ensure_ascii=False), encoding="utf-8",
    )
    (automas_dir / "config" / "QueueConfig.json").write_text(
        json.dumps({
            "instances": [{"uid": "q-night", "type": "QueueConfig"}],
            "q-night": {
                "Info": {"Name": "晚班", "TimeEnabled": True, "CycleEnabled": False},
                "SubConfigsInfo": {
                    "QueueItem": {
                        "instances": [{"uid": "qi-1"}],
                        "qi-1": {"Info": {"ScriptId": "sid-maa"}},
                    },
                    "TimeSet": {
                        "instances": [{"uid": "qt-1"}],
                        "qt-1": {"Info": {"Enabled": True, "Time": "21:30"}},
                    },
                },
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    orig_mas = commands._mas
    orig_live = stagegate._live_maa_users
    orig_config = Config

    class _CfgStub:
        def __init__(self, *a, **kw):
            self.maa_dir = maa_dir
            self.automas_dir = automas_dir
            self.state_dir = eng.cfg.state_dir

    import ark_relay.core.config as cfg_mod
    cfg_mod.Config = _CfgStub

    def fake_mas(path: str, body=None, timeout=10):
        if path == "/api/scripts/get":
            return {"data": {"sid-maa": {"Info": {"Name": "MAA", "Path": str(maa_dir)}}}}
        if path == "/api/scripts/user/get":
            return {"data": {"uid-1": user_state}}
        if path == "/api/scripts/user/update":
            for k, v in ((body or {}).get("data") or {}).items():
                if isinstance(v, dict) and isinstance(user_state.get(k), dict):
                    user_state[k].update(v)
                else:
                    user_state[k] = v
            return {"status": "success", "code": 200}
        raise AssertionError(f"unexpected _mas path: {path}")

    commands._mas = fake_mas
    stagegate._live_maa_users = lambda mas_get=None: [user_state]
    try:
        Path(target_str).unlink()
        stagegate._cache.update(sig=None, keys=None)
        ok_ds1, msg_ds1 = commands.apply_for_cfg(eng.cfg, {"action": "set_stage", "value": "DS-1", "confirmed": True})
        check("commands set_stage DS-1 auto-generates task and updates stage",
              (ok_ds1, user_state["Stage"]["Stage"], Path(target_str).exists(), "DS-1" in msg_ds1),
              (True, "DS-1", True, True))

        # Remove generated file and verify stagegate.step self-heals DS-2 before due verdict
        user_state["Stage"]["Stage"] = "DS-2"
        Path(target_str).unlink()
        stagegate._cache.update(sig=None, keys=None)
        t_during = datetime(2026, 12, 3, 21, 25, tzinfo=SERVER_TZ)
        stagegate.step(eng.cfg, notifier, t_during, lead_min=stagegate.LEAD_MIN)
        check("stagegate.step self-heals DS-2 when _ark_relay_stages.json was wiped",
              (Path(target_str).exists(), stagegate.check("DS-2", maa_dir)[0]),
              (True, stagegate.YES))

        # 4. Expiry handling: DS-2 is NOT expired on 2026-12-03, IS expired on 2026-12-16 04:05 even after StageActivityV2 rotation
        check("DS-2 active on 12-03",
              ak_activity.expired_stage_info("DS-2", automas_dir, maa_dir=maa_dir, state_dir=eng.cfg.state_dir, now=t_during),
              None)
        t_after = datetime(2026, 12, 16, 4, 5, tzinfo=SERVER_TZ)
        exp_live = ak_activity.expired_stage_info("DS-2", automas_dir, maa_dir=maa_dir, state_dir=eng.cfg.state_dir, now=t_after)
        check("DS-2 expired on 12-16 04:05 with only DS-6..8 listed",
              (exp_live or {}).get("name"), "星星不愿入睡")

        (maa_dir / "cache" / "gui" / "StageActivityV2.json").write_text(
            json.dumps({"Official": {"sideStoryStage": {}}}, ensure_ascii=False), encoding="utf-8",
        )
        ok_fb, _ = ak_activity.fallback_expired_stage(eng.cfg, notifier, now=t_after)
        check("DS-2 expired fallback reverts to 1-7 + MedicineNumb=0 after rotation",
              (ok_fb, user_state["Stage"]["Stage"], user_state["Stage"]["MedicineNumb"]),
              (True, "1-7", 0))
    finally:
        cfg_mod.Config = orig_config
        commands._mas = orig_mas
        stagegate._live_maa_users = orig_live


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_r14_replay_snow_mountain,
        _part_r14_engine_tick_integration,
        _part_friend_events_allowlist_and_integrations,
        _part_friend_events_dual_hardlock_and_http,
        _part_engine_tick_flush_and_dual_lock_transition,
        _part_friend_events_concurrent_stress,
        _part_set_maa_os4_medicine999,
        _part_full_fields_1201,
        _part_multipool_ef_ww_1201,
        _part_expired_stage_fallback_and_restore_1203,
        _part_sidestory_early_stage_autonav_and_expiry_1203,
    ]))
