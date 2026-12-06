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

import logging
import threading
import time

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


def skland_session(cfg) -> dict:
    """{cred, token, dId, uid, efRole, efServer} for the page, or {"错误": ...}."""
    from ark_relay.core import skland  # noqa: PLC0415
    if not getattr(cfg, "skland_token", ""):
        return {"错误": "没配森空岛 token"}
    with _SESSION_LOCK:
        try:
            now_m = time.monotonic()
            if _session["sk"] is not None:
                made_at = float(_session.get("made_at") or 0.0)
                if made_at and now_m - made_at >= _SESSION_TTL_S:
                    _session["sk"] = None
                elif ("efRole" not in _session["sk"]
                      and now_m >= _session.get("ef_retry_at", float("inf"))):
                    _session["sk"] = None
            if _session["sk"] is None:
                _session.pop("ef_retry_at", None)
                did = skland.get_did()
                cred = skland.login(cfg.skland_token, did)
                cred = skland.refresh(cred)
                sk = {"cred": cred.cred, "token": cred.token, "dId": did}
                # 统一复用 skland.arknights_uid（遵循 isDefault 与多角色保护），不再盲选第一条绑定
                try:
                    ak_uid = skland.arknights_uid(cred)
                    if ak_uid:
                        sk["uid"] = str(ak_uid)
                except Exception as exc:  # noqa: BLE001
                    log.info("明日方舟绑定角色没读到：%s", exc)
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
                if _probe_stamina(skland, cred, sk):
                    _session["sk"] = sk
                    _session["made_at"] = now_m
                    _session.pop("failed", None)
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
