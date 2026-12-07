"""终末地母本（AUTO-MAS 下的 mxu-MaaEnd.json）的临时占用：唯一所有者。

中继有两处会临时改母本、用完再改回：补跑背包满时把存放背包开着排到最前（makeup），
基质刷垫子补刷时只勾基质刷取（essence）。同一时刻只许一家占着，占用记一份状态：
- state/makeup/narrow.json：占用者 owner、run_id、时间 at、改动前每个实例的任务顺序和开关；
- state/makeup/master-backup.json：改动前的母本全文，记录读不出来时用它整份改回；
- state/makeup/restore-failed.json：记录和全文都读不出来、没法自动改回时的标记（已报过群），
  在有人删掉 narrow.json 之前谁都不再动母本。

谁要动母本先问 holder()；忙闲判定（busy.py）、补跑、基质补刷都只问这里，不再互相点名对方的文件。
旧版中继的基质补刷把同样三份文件写在 state/essence/ 下：读的时候两处都认（那边的一律算基质补刷占着），
改回后那边的文件随之删掉；新写只写 state/makeup/ 一处。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from ark_relay.core.config import SERVER_TZ, atomic_write_text

# 占用者：补跑、基质刷垫子补刷；占用记录读不出来时不知道是谁的，记成 UNKNOWN，哪一家都可以去改回
MAKEUP, ESSENCE, UNKNOWN = "makeup", "essence", "?"
LABEL = {MAKEUP: "补跑", ESSENCE: "基质刷垫子补刷"}
_FLAG_KEYS = ("enabled", "enabledByController")


def _place(sd) -> tuple[Path, str]:
    """(放占用文件的目录, 那里的记录没写占用者时算谁的)：旧版留在 state/essence/ 的优先认那边。"""
    old = Path(sd) / "essence"
    if (old / "narrow.json").exists():
        return old, ESSENCE
    return Path(sd) / "makeup", MAKEUP


def _read_json(path: Path):
    """读出来的 JSON；没有或读不出来时 None。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def holder(sd) -> str:
    """现在谁占着母本：MAKEUP / ESSENCE / UNKNOWN（记录读不出来）；没人占着时 ''。"""
    if not sd:
        return ""
    d, default = _place(sd)
    if not (d / "narrow.json").exists():
        return ""
    rec = _read_json(d / "narrow.json")
    if isinstance(rec, dict):
        return str(rec.get("owner") or default)
    return ESSENCE if default == ESSENCE else UNKNOWN     # 旧版 state/essence/ 下的只可能是基质补刷的


def held_by(sd, owner: str) -> bool:
    """`owner` 占着（记录读不出来的也算，它可能就是这一家的）。"""
    return holder(sd) in (owner, UNKNOWN)


def since(sd) -> datetime | None:
    """这次占用从什么时候起：优先读记录里的 at，读不出来就用文件修改时间；没人占着时 None。"""
    if not holder(sd):
        return None
    nf = _place(sd)[0] / "narrow.json"
    rec = _read_json(nf)
    from ark_relay.features.makeup import _at  # noqa: PLC0415
    if isinstance(rec, dict) and (t := _at(rec.get("at"))) is not None:
        return t
    try:
        return datetime.fromtimestamp(nf.stat().st_mtime, tz=SERVER_TZ)
    except OSError:
        return None


def broken(sd) -> bool:
    """上次临时改动没能改回、正等人处理（在那之前谁都不再动母本）。"""
    return bool(sd) and (_place(sd)[0] / "restore-failed.json").exists()


def flags_of(task: dict) -> dict:
    """任务身上现有的开关字段。"""
    return {f: task[f] for f in _FLAG_KEYS if f in task}


def keys(tasks: list) -> list[str]:
    """每个任务一个挪了位置也不变的键：有 id 用 id，没有就用任务名加它前面同名无 id 任务的个数。"""
    out: list[str] = []
    seen: dict[str, int] = {}
    for t in tasks:
        if t.get("id"):
            out.append(f"id:{t.get('id')}")
        else:
            n = str(t.get("taskName") or "")
            k = seen.get(n, 0)
            seen[n] = k + 1
            out.append(f"name:{n}#{k}")
    return out


def _snapshot(doc: dict) -> list[dict]:
    """每个实例：任务顺序和各任务的开关（只记现有的字段）。"""
    out = []
    for inst in doc.get("instances") or []:
        tasks = inst.get("tasks") or []
        ks = keys(tasks)
        out.append({"order": ks, "flags": {k: flags_of(t) for k, t in zip(ks, tasks, strict=True)}})
    return out


def _saved_ok(saved) -> bool:
    return (isinstance(saved, dict) and saved.get("v") == 2 and isinstance(saved.get("instances"), list)
            and all(isinstance(i, dict) and isinstance(i.get("order"), list) and isinstance(i.get("flags"), dict)
                    for i in saved["instances"]))


def acquire(sd, owner: str, run_id: str, now: datetime, master: Path, text: str, doc: dict) -> None:
    """`owner` 占住母本并把改好的 `doc` 写进去。`text` 是改之前读到的母本全文：先存它的全文备份，
    再存改动前的顺序和开关（两份都原子写），最后才写母本。已经占着时不覆盖原来那份记录。"""
    d, _ = _place(sd)
    nf = d / "narrow.json"
    if not nf.exists():
        d.mkdir(parents=True, exist_ok=True)
        # 全文备份先写：narrow.json 只要在，备份就一定在
        atomic_write_text(d / "master-backup.json", text)
        atomic_write_text(nf, json.dumps({"v": 2, "owner": owner, "run_id": run_id, "at": now.isoformat(),
                                          "instances": _snapshot(json.loads(text))}, ensure_ascii=False))
    atomic_write_text(master, json.dumps(doc, ensure_ascii=False, indent=2))


def restore(cfg, owner: str | None = None, notifier=None) -> tuple[str, str]:
    """把临时改过的母本改回原样。`owner` 给了时只改回这一家（或不知道是谁）的占用，None 时谁的都改回。

    返回 (日志一句, '') 改回了；('', '') 没什么要改回的；('', 原因) 改不回。从不往外抛。
    - 没人占着：顺手清掉残留的恢复失败标记和孤立的全文备份（人按告警删了 narrow.json 就是这样）；
    - 记录读不出来：用全文备份整份改回；全文备份也读不出来：写恢复失败标记，报一次群。
    """
    from ark_relay.features.makeup import _master_file  # noqa: PLC0415
    sd = getattr(cfg, "state_dir", None)
    if not sd:
        return "", ""
    who = holder(sd)
    if owner and who not in (owner, UNKNOWN, ""):
        return "", ""
    lg = logging.getLogger(f"ark.{who if who in LABEL else owner or MAKEUP}")
    label = LABEL.get(who) or LABEL.get(owner or MAKEUP)
    d, _ = _place(sd)
    nf, bf, xf = d / "narrow.json", d / "master-backup.json", d / "restore-failed.json"
    try:
        if not who:
            for old in {d, Path(sd) / "essence"}:
                for name, what in (("restore-failed.json", "恢复失败标记"), ("master-backup.json", "母本备份")):
                    if (old / name).exists():
                        lg.info("%s：narrow.json 已不在，清掉残留的%s %s", label, what, old / name)
                        (old / name).unlink(missing_ok=True)
            return "", ""
        f = _master_file(cfg)
        if f is None:
            return "", "找不到终末地的母本"
        saved = _read_json(nf)
        if not _saved_ok(saved):
            return _from_backup(f, nf, bf, xf, who, label, notifier, lg)
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            for inst, s in zip(doc.get("instances") or [], saved["instances"], strict=False):
                tasks = inst.get("tasks") or []
                rank = {k: n for n, k in enumerate(s["order"])}
                pairs = sorted(zip(keys(tasks), tasks, strict=True), key=lambda kt: rank.get(kt[0], len(rank)))
                for k, t in pairs:
                    if not isinstance(old := s["flags"].get(k), dict):
                        continue
                    for fk in _FLAG_KEYS:
                        if fk in old:
                            t[fk] = old[fk]
                        else:
                            t.pop(fk, None)
                if "tasks" in inst:
                    inst["tasks"] = [t for _, t in pairs]
            atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
            back = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            lg.warning("%s：母本改回时读写不成", label, exc_info=True)
            return "", f"母本改回时读写不成（{type(exc).__name__}: {exc}）"
        got = _snapshot(back)
        for i, s in enumerate(saved["instances"][:len(got)]):
            g = got[i]
            if (any(g["flags"].get(k) != v for k, v in s["flags"].items() if k in g["flags"])
                    or [k for k in g["order"] if k in s["flags"]] != [k for k in s["order"] if k in g["flags"]]):
                return "", "母本改回后读出来和原样不一样"
        nf.unlink()
        bf.unlink(missing_ok=True)
        xf.unlink(missing_ok=True)
        return f"母本里的终末地任务已改回原样（{saved.get('run_id', '')} {label}时临时改过）", ""
    except Exception as exc:  # noqa: BLE001
        lg.warning("%s：母本改回时发生未预期异常", label, exc_info=True)
        return "", f"母本改回时出错（{type(exc).__name__}: {exc}）"


def _from_backup(f: Path, nf: Path, bf: Path, xf: Path, who: str, label: str, notifier, lg) -> tuple[str, str]:
    """占用记录读不出来：用全文备份整份改回；备份也读不出来就记恢复失败标记并报一次群。"""
    try:
        text = bf.read_text(encoding="utf-8")
        json.loads(text)
    except (OSError, ValueError):
        _stamp_failed(f, nf, xf, who, label, notifier, lg)
        return "", "临时改动的记录和完整备份都读不出来，母本没法自动改回"
    try:
        atomic_write_text(f, text)
        same = f.read_text(encoding="utf-8") == text
    except OSError as exc:
        lg.warning("%s：母本用完整备份改回时写不进去", label, exc_info=True)
        return "", f"母本用完整备份改回时写不进去（{type(exc).__name__}: {exc}）"
    if not same:
        return "", "母本用完整备份改回后读出来不一样"
    nf.unlink()
    bf.unlink(missing_ok=True)
    xf.unlink(missing_ok=True)
    lg.warning("%s：临时改动的记录读不出来，母本已用完整备份改回", label)
    return "母本里的终末地任务已用完整备份改回原样（临时改动的记录读不出来）", ""


def _stamp_failed(f: Path, nf: Path, xf: Path, who: str, label: str, notifier, lg) -> None:
    from ark_relay.core import texts  # noqa: PLC0415
    stamp = _read_json(xf)
    if not isinstance(stamp, dict):
        stamp = {"at": datetime.now(tz=SERVER_TZ).isoformat(), "alerted": False, "master": str(f), "narrow": str(nf)}
        lg.warning("%s：终末地母本临时改过，记录和备份都读不出来，没法自动改回（%s）", label, nf)
    if not stamp.get("alerted") and notifier is not None:
        title = texts.ESSENCE_FOLLOWUP_RESTORE_FAILED if who == ESSENCE else texts.MAKEUP_RESTORE_FAILED
        errs = notifier.send(title, f"终末地设置被临时改过，自动改回失败，已交给我们这边去改回。\n终末地设置文件：{f}\n临时改动前的开关记录（读不出来）：{nf}\n我们这边改好后会删掉这份记录，补跑才会再用；在那之前补跑不再改终末地的设置。", alert=True)
        stamp["alerted"] = not errs
    try:
        xf.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(xf, json.dumps(stamp, ensure_ascii=False))
    except OSError:
        lg.warning("%s：没能记下母本改回失败（%s）", label, xf, exc_info=True)
