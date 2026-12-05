"""月卡到期登记/提醒，以及「脚本运行期间收到的手机指令排队等待」磁盘队列（CmdQueue）。"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from ark_relay.core.config import SERVER_TZ, atomic_write_bytes, atomic_write_text
from ark_relay.features.phone_parts.wire import MAX_AGE, cos_action_max_age

log = logging.getLogger("ark.phone")
_log_monthcard = logging.getLogger("ark.monthcard")
_MONTHCARD_LOCK = threading.RLock()

# 三个游戏每次购买月卡增加的有效天数。
DAYS = {
    "明日方舟": 30,
    "终末地": 30,
    "鸣潮": 30,
}

WARN_DAYS = 5          # 临近到期前 5 天开始提醒
MAX_ADD = 12
MAX_LEFT = 400
FILE = "monthcard.json"
# 允许登记的最远最后领取日：现有最多 400 天 + 连买 12 次月卡。
MAX_AHEAD = MAX_LEFT + 30 * MAX_ADD


def _today() -> date:
    return datetime.now(tz=SERVER_TZ).date()


def _load(state_dir, *, strict: bool = False) -> dict:
    from ark_relay.core import statestore  # noqa: PLC0415
    path = Path(state_dir) / FILE
    with _MONTHCARD_LOCK:
        raw = b""
        for wait in (*statestore.LOCK_WAITS, None):
            try:
                raw = path.read_bytes()
                break
            except FileNotFoundError:
                return {}
            except OSError as exc:
                if wait is not None and statestore.locked(exc):
                    time.sleep(wait)
                    continue
                if strict:
                    raise
                _log_monthcard.warning("月卡记录 monthcard.json 暂时读不到，本次按空的读、不改原文件", exc_info=True)
                return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("monthcard.json root is not a JSON object")
            return data
        except ValueError:
            # 文件内容损坏时把坏文件另存为 .bad，strict 模式下绝不返回空字典以免覆写清库。
            bad = Path(state_dir) / (FILE + ".bad")
            saved_bad = False
            bad_err = ""
            try:
                atomic_write_bytes(bad, raw)
                saved_bad = True
            except OSError as bexc:
                bad_err = str(bexc) or type(bexc).__name__
            if saved_bad:
                _log_monthcard.debug("月卡记录文件已另存为 %s", bad)
                _log_monthcard.error("月卡记录文件内容损坏，旧内容已另存备份%s",
                                     "（本次拒绝覆写）" if strict else "，本次按空展示", exc_info=True)
            else:
                _log_monthcard.debug("月卡记录另存备份失败：%s", bad_err)
                _log_monthcard.error("月卡记录文件内容损坏且另存备份失败%s",
                                     "，本次拒绝覆写" if strict else "，本次按空展示", exc_info=True)
            if strict:
                raise
            return {}


def _save(state_dir, data: dict) -> None:
    from ark_relay.core import statestore  # noqa: PLC0415
    path = Path(state_dir) / FILE
    with _MONTHCARD_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        statestore.write_waiting(path, json.dumps(data, ensure_ascii=False, indent=1), write=atomic_write_text)


def _md(d: date) -> str:
    return f"{d.month} 月 {d.day} 日"


def _line(game: str, last: date, today: date) -> str:
    left = (last - today).days
    if left < 0:
        return f"{game}月卡：已过期（最后一次领取是 {_md(last)}）"
    return f"{game}月卡：最后一次领取 {_md(last)}（还剩 {left} 天）"


def _int(v, lo: int, hi: int) -> "int | None":
    if isinstance(v, bool):
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi and str(n) == str(v).strip() else None


def _when(v) -> "datetime | None":
    """解析手机端发来的 ISO 时间戳（含末尾 Z）或本地已存时间戳。"""
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        t = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=SERVER_TZ)


def _iso_date(v) -> "date | None":
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        return date.fromisoformat(v.strip())
    except ValueError:
        return None


def _parse_monthcard_cmd(cmd: dict, today: date) -> "tuple[str, tuple | None]":
    game = str(cmd.get("game") or "").strip()
    if game not in DAYS:
        return f"月卡：不认识的游戏 {game!r}，只认 明日方舟 / 终末地 / 鸣潮", None
    has_add, has_left = cmd.get("add") is not None, cmd.get("left") is not None
    if has_add == has_left:
        return "月卡：add（充值次数）和 left（还剩几天）要填且只填一个", None
    at = _when(cmd.get("at"))
    if cmd.get("at") is not None and at is None:
        return f"月卡：登记时间看不懂，收到 {cmd.get('at')!r}", None
    phone_last = None
    if cmd.get("last") is not None:
        try:
            phone_last = date.fromisoformat(str(cmd.get("last")).strip())
        except ValueError:
            return f"月卡：最后领取日要是 YYYY-MM-DD，收到 {cmd.get('last')!r}", None
        if (phone_last - today).days > MAX_AHEAD:
            return f"月卡：最后领取日 {phone_last.isoformat()} 离今天超过 {MAX_AHEAD} 天，没记", None
    left, n = None, None
    if has_left:
        left = _int(cmd.get("left"), 0, MAX_LEFT)
        if left is None:
            return f"月卡：还剩天数要是 0 到 {MAX_LEFT} 的整数，收到 {cmd.get('left')!r}", None
    else:
        n = _int(cmd.get("add"), 1, MAX_ADD)
        if n is None:
            return f"月卡：充值次数要是 1 到 {MAX_ADD} 的整数，收到 {cmd.get('add')!r}", None
    return "", (game, has_left, at, phone_last, left, n)


def apply(state_dir, cmd: dict, today: "date | None" = None) -> tuple[bool, str]:
    """处理手机发来的月卡登记指令：`{"game", "add": N}` 或 `{"game", "left": X}`。"""
    today = today or _today()
    err, parsed = _parse_monthcard_cmd(cmd, today)
    if err or parsed is None:
        return False, err
    game, has_left, at, phone_last, left, n = parsed
    with _MONTHCARD_LOCK:
        try:
            data = _load(state_dir, strict=True)
        except OSError:
            _log_monthcard.warning("月卡记录文件暂时读不到，本次登记没写进去", exc_info=True)
            return False, "月卡：记录文件暂时读不到，这次没改动"
        except ValueError:
            return False, "月卡：记录文件内容损坏，已拒绝覆写以免清空旧登记"
        raw_rec = data.get(game)
        rec = dict(raw_rec) if isinstance(raw_rec, dict) else {}
        stored = _when(rec.get("set"))
        prev = _iso_date(rec.get("last"))
        if at is not None and stored is not None and at < stored and prev is not None:
            return True, _line(game, prev, today) + "（已有更晚的登记，这条没改）"
        if phone_last is not None:
            last = phone_last
        elif has_left:
            last = today + timedelta(days=left)
        else:
            base_day = at.astimezone(SERVER_TZ).date() if at is not None else today
            if prev is not None and prev >= base_day:
                last = prev + timedelta(days=DAYS[game] * n)
            else:
                # 首次登记或已过期重新购买：购买当天算第 1 天。
                last = base_day + timedelta(days=DAYS[game] * n - 1)
        rec.update(last=last.isoformat(),
                   set=(at or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ).isoformat(timespec="milliseconds"))
        data[game] = rec
        try:
            _save(state_dir, data)
        except OSError:
            _log_monthcard.warning("月卡记录 monthcard.json 暂时写不进去，本次登记没保存", exc_info=True)
            return False, "月卡：记录文件 monthcard.json 暂时写不进去，这次没保存"
        return True, _line(game, last, today)


def _status_from(data: dict, today: date) -> dict:
    out = {}
    for game, rec in data.items():
        if game not in DAYS or not isinstance(rec, dict) or not rec.get("last"):
            continue
        last = _iso_date(rec.get("last"))
        if last is None:
            continue
        left = (last - today).days
        out[game] = {"最后领取": last.isoformat(), "还剩": left, "已过期": left < 0}
        if rec.get("set"):
            out[game]["登记于"] = rec["set"]
    return out


def status(state_dir, today: "date | None" = None) -> dict:
    """整理给手机端显示的 `relay.月卡` 字典（仅包含已登记的游戏）。"""
    today = today or _today()
    with _MONTHCARD_LOCK:
        data = _load(state_dir)
    return _status_from(data, today)


def due_items(state_dir, today: "date | None" = None) -> list[dict]:
    """返回今天临期需要提醒的月卡列表（0 <= 剩余天数 <= WARN_DAYS，且今天尚未提醒过）。"""
    today = today or _today()
    with _MONTHCARD_LOCK:
        data = _load(state_dir)
    if data.get("_notified") == today.isoformat():
        return []
    due = [(g, v) for g, v in _status_from(data, today).items() if 0 <= v["还剩"] <= WARN_DAYS]
    due.sort(key=lambda gv: gv[1]["还剩"])
    out = []
    for g, v in due:
        last_d = date.fromisoformat(v["最后领取"])
        out.append({
            "game": g,
            "days_left": int(v["还剩"]),
            "last": str(v["最后领取"]),
            "line": f"{g}月卡还剩 {v['还剩']} 天，最后一次领取是 {last_d.month}月{last_d.day}日，记得续费。",
        })
    return out


def due_notice(state_dir, today: "date | None" = None) -> "tuple[str, str] | None":
    """生成今天的月卡临期推送（标题, 正文）；无临期或今日已推则返回 None。"""
    items = due_items(state_dir, today=today)
    if not items:
        return None
    return "💳 月卡快到期", "\n".join(it["line"] for it in items)


def mark_sent(state_dir, today: "date | None" = None) -> None:
    """记录今日月卡临期提醒已发，避免当天重复推送。"""
    with _MONTHCARD_LOCK:
        try:
            data = _load(state_dir, strict=True)
        except (OSError, ValueError):
            _log_monthcard.warning("月卡记录文件暂时读不到或内容损坏，本次不记已提醒以免盖掉登记", exc_info=True)
            return
        data["_notified"] = (today or _today()).isoformat()
        try:
            _save(state_dir, data)
        except OSError:
            _log_monthcard.warning("月卡已提醒标记暂时写不进 monthcard.json", exc_info=True)


# ---------- 脚本运行期间排队的手机指令队列（落盘防重启丢失） ----------

CMD_QUEUE_FILE = "phone-queue.json"
# 会直接发起一趟运行的指令（脚本在跑时当场拒绝不排队，避免跑完后再叠一趟）。
DISPATCHING_ACTIONS = frozenset({"run_now", "echo_farm"})
# 保留最近多少条已执行排队指令的去重键。
CMD_QUEUE_DONE_KEEP = 200
_CMD_QUEUE_LOCK = threading.Lock()


def cmd_key(body: dict) -> str:
    """单条排队指令的唯一去重键：优先用跨通道 `cmd_id`，其次 `ntfy_id`，都没有时按发送时间+正文算哈希。"""
    meta = (body or {}).get("_meta") or {}
    if meta.get("cmd_id"):
        return str(meta["cmd_id"])
    if meta.get("ntfy_id"):
        return str(meta["ntfy_id"])
    rest = {k: v for k, v in (body or {}).items() if k != "_meta"}
    raw = json.dumps([meta.get("sent"), rest], ensure_ascii=False, sort_keys=True, default=str)
    return "h:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


QUEUED, RESENT, SAME = "queued", "resent", "same"


def _content(body: dict) -> str:
    """剥掉 `_meta` 后的纯指令正文，用于判断连续两次按键是不是完全一样的改法。"""
    return json.dumps({k: v for k, v in (body or {}).items() if k != "_meta"},
                      ensure_ascii=False, sort_keys=True, default=str)


def _item_keys(item: dict) -> list[str]:
    """一条排队项自身的去重键以及被合并进来的重复按键键。"""
    return [cmd_key(item["body"])] + [str(k) for k in item.get("also") or []]


def item_sent(item: dict) -> "int | None":
    """排队项最新一次按键的发出时间戳，供最终回执一次应答所有重复按键（D207）。"""
    meta = (item.get("body") or {}).get("_meta") or {}
    times = [t for t in (meta.get("sent"), item.get("resent"))
             if isinstance(t, int) and not isinstance(t, bool)]
    return max(times) if times else None


class CmdQueue:
    """脚本运行期间到达的改配置指令队列（先进先出，原子落盘，防重启丢失与重复执行）。"""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / CMD_QUEUE_FILE

    def _read(self, *, strict: bool = False) -> dict:
        from ark_relay.core import statestore  # noqa: PLC0415
        text = ""
        for wait in (*statestore.LOCK_WAITS, None):
            try:
                text = self.path.read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                return {"items": [], "done": []}
            except OSError as exc:
                if wait is not None and statestore.locked(exc):
                    time.sleep(wait)
                    continue
                if strict:
                    raise
                log.warning("手机指令排队文件读不出来，按空的处理\n文件：%s", self.path, exc_info=True)
                return {"items": [], "done": []}
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("phone-queue root is not a JSON object")
        except ValueError:
            bad = self.path.with_name(self.path.name + ".bad")
            saved_bad = False
            try:
                atomic_write_text(bad, text)
                saved_bad = True
            except OSError:
                saved_bad = False
            note = "旧内容已另存备份" if saved_bad else "旧内容另存备份也失败"
            log.debug("手机指令排队文件 %s 内容损坏（备份：%s）", self.path, bad if saved_bad else "失败")
            if strict:
                log.error("手机指令排队文件内容损坏（%s），拒绝覆写清空队列", note, exc_info=True)
                raise
            log.warning("手机指令排队文件内容损坏（%s），本次按空查看", note, exc_info=True)
            return {"items": [], "done": []}
        items = [i for i in data.get("items") or [] if isinstance(i, dict) and isinstance(i.get("body"), dict)]
        done = [str(d) for d in data.get("done") or []]
        return {"items": items, "done": done}

    def _write(self, data: dict) -> None:
        from ark_relay.core import statestore  # noqa: PLC0415
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data["done"] = data["done"][-CMD_QUEUE_DONE_KEEP:]
        statestore.write_waiting(self.path, json.dumps(data, ensure_ascii=False), write=atomic_write_text)

    def add(self, body: dict, now: "float | None" = None) -> str:
        """入队一条指令：新入队返 QUEUED；已排/已跑返 SAME；与队尾同动作内容一致则折叠返 RESENT。"""
        key = cmd_key(body)
        with _CMD_QUEUE_LOCK:
            data = self._read(strict=True)
            if key in data["done"] or any(key in _item_keys(i) for i in data["items"]):
                return SAME
            action = (body or {}).get("action")
            last = next((i for i in reversed(data["items"]) if i["body"].get("action") == action), None)
            if last is not None and _content(last["body"]) == _content(body):
                last["also"] = [str(k) for k in last.get("also") or []] + [key]
                sent = ((body or {}).get("_meta") or {}).get("sent")
                if isinstance(sent, int):
                    last["resent"] = max(sent, last["resent"]) if isinstance(last.get("resent"), int) else sent
                self._write(data)
                return RESENT
            data["items"].append({"body": body, "queued": int(now if now is not None else time.time())})
            self._write(data)
            return QUEUED

    def __len__(self) -> int:
        if not self.path.is_file():
            return 0
        with _CMD_QUEUE_LOCK:
            return len(self._read()["items"])

    def holds(self, body: dict) -> bool:
        """检查指令是否已落盘在排队文件里（等待中、被合并或已取出执行，供上机自检 #23 使用）。"""
        key = cmd_key(body)
        with _CMD_QUEUE_LOCK:
            data = self._read()
        return key in data["done"] or any(key in _item_keys(i) for i in data["items"])

    def pop(self) -> "dict | None":
        """取出队头最老指令并同步记入 done（先记再跑，宁可崩掉少跑也不重复跑两次）。"""
        with _CMD_QUEUE_LOCK:
            data = self._read(strict=True)
            if not data["items"]:
                return None
            item = data["items"].pop(0)
            data["done"].extend(_item_keys(item))
            self._write(data)
            return item


def cmd_expired(item: dict, now: "float | None" = None) -> bool:
    """检查排队指令是否过期：ntfy 通道沿用 24 小时 MAX_AGE，COS 通道按动作区分 12 小时（即时开跑）与 7 天（配置）。"""
    body = item.get("body") or {}
    meta = body.get("_meta") or {}
    if meta.get("via") == "cos":
        limit = cos_action_max_age(str(body.get("action") or ""))
    else:
        limit = MAX_AGE
    sent = item_sent(item)
    if sent is None:
        sent = item.get("queued")
    if isinstance(sent, bool) or not isinstance(sent, (int, float)):
        return False
    return (now if now is not None else time.time()) - sent > limit
