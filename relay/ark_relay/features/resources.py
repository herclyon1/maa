"""What the phone page needs to read the games' stamina **itself** (web/stamina.js
asks 森空岛 and 库街区 straight from the browser - both APIs answer cross-origin;
measured 2026-09-15). The user, 2026-09-15: 「你直接在网页上调取理智数」.

The one thing a browser cannot do is Skland's token -> code -> cred exchange
(as.hypergryph.com sends no CORS headers), so the relay does that once per
process with the SKLAND_TOKEN it already holds and puts the resulting session
(cred, signing token, device id, the account ids) into the phone snapshot -
the same PIN-sealed channel that carries the config. The page stores it and
signs its own requests from then on. Today's run count comes from the ledger.
Nothing here runs on a timer.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path

from ark_relay.core.ledger import _launch_miss, episode_kinds, manual_stop, retried_notes, split_test

log = logging.getLogger("ark.resources")

# today() runs on every phone-state publish and a WARNING is a group message:
# an unreadable ledger is said once per condition (as WeeklyBossGate._last_error),
# forgotten once it reads again.
_last_error: dict[str, str] = {}

_SESSION_LOCK = threading.Lock()
_SESSION_TTL_S = 1800.0
_session: dict = {"sk": None, "made_at": 0.0}     # 带 TTL 与锁保护，防休眠/令牌轮换后永久失效
# When this process made the session, and Endfield's stamina block as Skland gave it to the
# same session - the keys web/stamina.js endfieldFromDungeon reads first
# (curStamina / maxStamina / maxTs). Never credentials.
_probe: dict = {"p": {}}    # one slot, replaced whole (see _probe_stamina)


def probe() -> dict:
    """{"at": unix time the session was made, "dungeon": {...}} or {"at", "错误": why};
    {} before any session (or after one failed)."""
    with _SESSION_LOCK:
        return dict(_probe["p"])


def _probe_stamina(skland, cred, sk: dict) -> bool:
    """One read of card/detail with the session just made, kept for the check #10.
    Returns False when an auth error (401/403) suggests the session should not be cached."""
    p: dict = {"at": time.time()}
    auth_bad = False
    if not sk.get("efRole"):
        p["错误"] = "会话里没有终末地的角色"
    else:
        try:
            card = skland.endfield_card(cred, sk["efRole"], sk.get("efServer") or "")
            dg = (card.get("detail") or {}).get("dungeon") if isinstance(card, dict) else None
            if isinstance(dg, dict):
                p["dungeon"] = {str(k): v for k, v in dg.items()}
            else:
                p["错误"] = f"森空岛的终末地详情里没有 detail.dungeon（有：{sorted(card)[:8] if isinstance(card, dict) else card}）"
        except Exception as exc:  # noqa: BLE001 - the check says it; the tile reads on its own
            p["错误"] = f"{type(exc).__name__}: {exc}"[:160]
            log.info("终末地体力没读到：%s", p["错误"])
            if "401" in str(exc) or "403" in str(exc):
                auth_bad = True
    _probe["p"] = p     # one store: probe() sees the old result or the new one, never a mix
    return not auth_bad


# One phone watch lease (quota.WATCH_LEASE_SEC): a page someone is looking at gets
# a retried Endfield lookup within the lease, without hitting Skland every publish.
from ark_relay.features.phone import WATCH_LEASE_SEC as EF_ROLE_RETRY_S  # noqa: E402


def _tok_sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _load_saved_session(state_dir, tok_sha: str) -> dict | None:
    """从 state.db 读取与当前 SKLAND_TOKEN 匹配的持久化森空岛会话（无 state_dir 或读失败时返 None）。"""
    if not state_dir:
        return None
    try:
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        got = StateStore(Path(state_dir)).get("queues", "skland_session")
        if (isinstance(got, dict) and got.get("tok_sha") == tok_sha
                and got.get("cred") and got.get("dId")):
            return dict(got)
    except Exception:  # noqa: BLE001 - 读盘失败退回重登，绝不阻断
        log.debug("读取持久化森空岛会话失败，退回常规登录", exc_info=True)
    return None


def _save_session(state_dir, sk: dict, tok_sha: str) -> None:
    """将可用森空岛会话写入 state.db，供重启或 TTL 到期时优先 refresh 复用同一 cred。"""
    if not state_dir or not sk.get("cred"):
        return
    try:
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        StateStore(Path(state_dir)).set("queues", "skland_session", {**sk, "tok_sha": tok_sha})
    except Exception:  # noqa: BLE001
        log.debug("保存持久化森空岛会话失败", exc_info=True)


def _fill_skland_roles(skland, cred, sk: dict, now_m: float) -> None:
    """按需补齐明日方舟 uid 与终末地 efRole/efServer（已有有效值则跳过重复请求）。"""
    if not sk.get("uid"):
        # 统一复用 skland.arknights_uid（遵循 isDefault 与多角色保护），不再盲选第一条绑定
        try:
            ak_uid = skland.arknights_uid(cred)
            if ak_uid:
                sk["uid"] = str(ak_uid)
        except Exception as exc:  # noqa: BLE001
            log.info("明日方舟绑定角色没读到：%s", exc)
    if not sk.get("efRole"):
        # Endfield wants roles[].roleId / serverId - uid + channelMasterId only earn a 403
        try:
            sk["efRole"], sk["efServer"] = skland.endfield_role(cred)
        except skland.SklandMultiRole as exc:
            from ark_relay.features import errwatch  # noqa: PLC0415
            from ark_relay.core import texts  # noqa: PLC0415
            log.warning("终末地角色不止一个，没有读：%s", exc,
                        extra={**errwatch.alarm(texts.SKLAND_MULTI_ROLE,
                                                (f"森空岛这次给了 {len(exc.roles)} 个终末地角色（角色编号 {'、'.join(str(r) for r, _ in exc.roles) or '（没给编号）'}），中继不知道该读哪一个，一个都没读。\n手机页上终末地的数字这次读不出来。已交给我们这边去查该读哪一个角色。")),
                               **errwatch.no_hold()})
        except Exception as exc:  # noqa: BLE001 - the tile says so, and the group hears it
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("终末地角色没找到：%s", exc, extra=errwatch.no_hold())
            _session["ef_retry_at"] = now_m + EF_ROLE_RETRY_S


def skland_session(cfg, state_dir=None) -> dict:
    """{cred, token, dId, uid, efRole, efServer} for the page, or {"错误": ...}.

    重启或 TTL 到期时优先拿已缓存的 cred 做 refresh 续签（不重新 login），避免反复签发新 cred
    把手机端正在用的森空岛会话踢成 HTTP 401；仅在无缓存或 refresh/探活失败时才回退到 login。
    """
    from ark_relay.core import skland  # noqa: PLC0415
    tok = getattr(cfg, "skland_token", "")
    if not tok:
        return {"错误": "没配森空岛 token"}
    sd = state_dir if state_dir is not None else getattr(cfg, "state_dir", None)
    tok_sha = _tok_sha(tok)
    with _SESSION_LOCK:
        try:
            now_m = time.monotonic()
            prev_sk = None
            if _session["sk"] is not None:
                made_at = float(_session.get("made_at") or 0.0)
                if made_at and now_m - made_at >= _SESSION_TTL_S:
                    prev_sk = dict(_session["sk"])
                    _session["sk"] = None
                elif ("efRole" not in _session["sk"]
                      and now_m >= _session.get("ef_retry_at", float("inf"))):
                    prev_sk = dict(_session["sk"])
                    _session["sk"] = None
            if _session["sk"] is None:
                _session.pop("ef_retry_at", None)
                reused_sk = None
                cand = prev_sk or _load_saved_session(sd, tok_sha)
                if cand and cand.get("cred") and cand.get("dId"):
                    try:
                        c0 = skland.Cred(cred=str(cand["cred"]), token=str(cand.get("token") or ""),
                                         dId=str(cand["dId"]))
                        c1 = skland.refresh(c0)
                        sk_try = {"cred": c1.cred, "token": c1.token, "dId": str(cand["dId"])}
                        for k in ("uid", "efRole", "efServer"):
                            if cand.get(k):
                                sk_try[k] = str(cand[k])
                        _fill_skland_roles(skland, c1, sk_try, now_m)
                        if _probe_stamina(skland, c1, sk_try):
                            reused_sk = sk_try
                    except Exception as exc:  # noqa: BLE001 - 旧 cred 失效时回退重新登录
                        log.info("森空岛旧会话续签失效（%s），改走重新登录", type(exc).__name__)
                if reused_sk is not None:
                    _session["sk"] = reused_sk
                    _session["made_at"] = now_m
                    _session.pop("failed", None)
                    _save_session(sd, reused_sk, tok_sha)
                    return dict(reused_sk)
                did = skland.get_did()
                cred = skland.login(tok, did)
                cred = skland.refresh(cred)
                sk = {"cred": cred.cred, "token": cred.token, "dId": did}
                _fill_skland_roles(skland, cred, sk, now_m)
                if _probe_stamina(skland, cred, sk):
                    _session["sk"] = sk
                    _session["made_at"] = now_m
                    _session.pop("failed", None)
                    _save_session(sd, sk, tok_sha)
                else:
                    _session["sk"] = None
                    _session["made_at"] = 0.0
                    return dict(sk)
            return dict(_session["sk"])
        except Exception as exc:  # noqa: BLE001 - the page shows the reason in the tile
            _session["sk"] = None
            _session["made_at"] = 0.0
            _probe["p"] = {}
            msg = f"{type(exc).__name__}: {exc}"[:120]
            if _session.get("failed") != msg:
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.warning("森空岛会话给不了手机页：%s", msg, extra=errwatch.no_hold())
            _session["failed"] = msg
            return {"错误": msg}


def kuro_session(cfg) -> dict:
    """导出库街区凭证（did/token）供手机端 401 自动换新登录；未配置时返回空字典。"""
    did = str(getattr(cfg, "kurobbs_did", "") or "").strip()
    tok = str(getattr(cfg, "kurobbs_token", "") or "").strip()
    if not (did and tok):
        return {}
    return {"did": did, "token": tok}


def today(state, day: str) -> dict:
    """Today's run count and failure count, from the day's ledger (core.State.read_ledger)."""
    try:
        entries = state.read_ledger(day)
        failed = _failed(entries, getattr(state, "dir", None))
    except Exception as exc:  # noqa: BLE001
        # No counts: the App would show 0 failures today as a fact.
        why = f"{type(exc).__name__}: {exc}"
        if _last_error.get("ledger") != why:
            log.warning("今天的账本读不到（%s），手机上今天跑了几趟、失败几趟这次不报", why)
            _last_error["ledger"] = why
        return {"错误": f"账本读不到：{why}"[:120]}
    _last_error.pop("ledger", None)
    return {"跑了": len(entries),
            "失败": failed,
            "最近": (entries[-1].get("script") if entries else "")}


def _failed(entries: list[dict], state_dir) -> int:
    """The day's failures aligned with ledger headline rules:
    only fold a `_launch_miss` entry when a later successful run for the same
    script exists in the day's real runs (never wash a script that only failed
    to launch all day into 0 failures).
    """
    from ark_relay.features.report import test_windows  # noqa: PLC0415 - avoids an import cycle
    real, _tests = split_test(entries, test_windows(state_dir))
    # 仅折叠同脚本后续确有成功记录覆写的启动失败；整天无成功覆写的启动失败保留计入失败数
    last_ok_idx: dict[str, int] = {}
    for i, e in enumerate(real):
        if e.get("ok"):
            last_ok_idx[str(e.get("script") or "")] = i
    filtered = [
        e for i, e in enumerate(real)
        if not (_launch_miss(e) and last_ok_idx.get(str(e.get("script") or ""), -1) > i)
    ]
    kinds, retried = episode_kinds(filtered), retried_notes(filtered)
    return sum(1 for e in filtered if not e.get("ok") and not manual_stop(e)
               and e.get("run_id") not in kinds and e.get("run_id") not in retried)


def _reading(role, stamp, energy, cap, daily, total):
    """只留角色摘要与核对所需的数字，取数时刻不等于游戏存档时刻。"""
    from ark_relay.features.activity import _parse_server_time  # noqa: PLC0415
    saved, _ = _parse_server_time(stamp)
    if not saved or not role or not all(str(x).isdecimal() for x in (energy, cap, daily, total)):
        return {}
    if not 0 < int(cap) or not 0 <= int(daily) <= int(total) or not int(total):
        return {}
    return dict(role=_tok_sha(role), saved=saved, at=int(time.time()), energy=int(energy), cap=int(cap),
                daily=int(daily), total=int(total))


def _read_game(cfg, game):
    from ark_relay.core import skland  # noqa: PLC0415
    if game == "OK-WW":
        from ark_relay.features.activity import fetch_wuwa_widget  # noqa: PLC0415
        w = fetch_wuwa_widget(**kuro_session(cfg), refresh=True, timeout=4)
        if not w or not w["refreshed"]:
            return {}
        return _reading(f"{w['server_id']}/{w['role_id']}", w["server_time"], w["waveplates"],
                        w["waveplates_max"], w["activity"], w["activity_max"])
    sk = skland_session(cfg)
    cred = skland.Cred(sk["cred"], sk["token"], dId=sk["dId"])
    if game == "MAA":
        reply = skland.get(cred, f"{skland.ARKNIGHTS_INFO_PATH}?uid={sk['uid']}")
        if reply.get("code") != 0:
            return {}
        status, daily = reply["data"]["status"], reply["data"]["routine"]["daily"]
        if str(status["uid"]) != sk["uid"]:
            return {}
        ap = status["ap"]
        cur, cap = int(ap["current"]), int(ap["max"])
        added = int(ap["lastApAddTime"])
        if cur < cap:
            if not 0 < added <= time.time():
                return {}
            cur = min(cap, cur + (int(time.time()) - added) // 360)
        return _reading(sk["uid"], status["storeTs"], cur, cap, daily["current"], daily["total"])
    detail = skland.endfield_card(cred, sk["efRole"], sk["efServer"])["detail"]
    base, ap, daily = detail["base"], detail["dungeon"], detail["dailyMission"]
    if str(base["roleId"]) != sk["efRole"]:
        return {}
    return _reading(f"{sk['efServer']}/{sk['efRole']}", base["saveTime"], ap["curStamina"], ap["maxStamina"],
                    daily["dailyActivation"], daily["maxDailyActivation"])


def shift_readings(cfg, games, budget=8):
    """同一班共用一次时间预算，不为等某款游戏同步卡住关机。"""
    readings = {}

    def fetch(game):
        try:
            readings[game] = _read_game(cfg, game)
        except Exception as exc:
            log.info("%s 官服进度没读到（%s）", game, type(exc).__name__)

    end = time.monotonic() + budget
    jobs = [threading.Thread(target=fetch, args=(g,), daemon=True) for g in games]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(max(0, end - time.monotonic()))
    return readings.copy()
