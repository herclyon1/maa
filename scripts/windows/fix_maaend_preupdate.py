"""Check (read-only by default) and fix MaaEnd pre-update settings on AUTO-MAS v5.10 (R-02).

On AUTO-MAS v5.8+, `MaaEndConfig.Update` defaults to `TakeoverEnabled: false` and
`Channel: stable`. With those defaults, AUTO-MAS never pre-updates MaaEnd before the
morning shift, breaking the pre-update handover.

Usage:
  python fix_maaend_preupdate.py [--file PATH] [--api] [--json]
      Read-only audit (default). Exit 0 = compliant, 2 = broken, 3 = unreadable/missing.

  python fix_maaend_preupdate.py --apply [--file PATH | --api] [--hardlock-file PATH]
      Apply `Update.TakeoverEnabled=true` and `Update.Channel=beta` after the machine
      is unlocked. Refuses with exit 4 while HARDLOCK.json is present.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_RELAY = _REPO / "relay"
if str(_RELAY) not in sys.path:
    sys.path.insert(0, str(_RELAY))

from ark_relay.core import mastercfg  # noqa: E402
from ark_relay.core.config import atomic_write_text, backup_file  # noqa: E402
from ark_relay.features import hardlock as _relay_hardlock  # noqa: E402

DEFAULT_SCRIPTS_YAML = Path(r"D:\ark\automas\config\scripts.yaml")
DEFAULT_HARDLOCK = Path(r"C:\ProgramData\ark-relay\state\HARDLOCK.json")
WANT_TAKEOVER = True
WANT_CHANNEL = mastercfg.MAAEND_PREUPDATE_WANT_CHANNEL


def check_hardlock(hardlock_file: Path = DEFAULT_HARDLOCK, *, explicit: bool | None = None) -> str:
    """Return non-empty lock reason if writes are forbidden; '' when unlocked.

    Delegates directly to `ark_relay.features.hardlock.active(state_dir, "relay")`
    so sticky state.json locks, corrupt files, and forged `locked:false`/`unlocked:true`
    files are all refused fail-closed. Also enforces `LOCKED_UNAVAILABLE.flag`.
    """
    _ = explicit
    state_dir = hardlock_file.parent
    flag = state_dir.parent / "LOCKED_UNAVAILABLE.flag"
    if flag.exists():
        return f"不可用标记 {flag} 存在，禁止写入"
    try:
        if _relay_hardlock.active(state_dir, "relay"):
            return f"中继硬锁生效中（{state_dir}），拒绝写入"
        if hardlock_file.name != _relay_hardlock.LOCK_FILE and hardlock_file.exists():
            data = json.loads(hardlock_file.read_text(encoding="utf-8-sig"))
            if not (isinstance(data, dict) and _relay_hardlock.released_ok(data.get("release"), "relay")):
                return f"硬锁文件 {hardlock_file} 未含合规解锁记录，拒绝写入"
    except Exception as exc:  # noqa: BLE001 - fail-closed on any hardlock check error
        return f"硬锁检查异常（{type(exc).__name__}），按锁定处理"
    return ""


def _mas_base() -> str:
    return f"http://127.0.0.1:{os.environ.get('ARK_MAS_PORT', '36163')}"


def _mas_post(path: str, body: dict | None = None, timeout: int = 15) -> dict:
    req = urllib.request.Request(
        _mas_base() + path,
        data=json.dumps(body or {}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        reply = json.loads(resp.read().decode("utf-8", "replace"))
    if isinstance(reply, dict) and "code" in reply and reply.get("code") != 200:
        raise RuntimeError(f"{path}: code={reply.get('code')} {reply.get('message') or ''}".strip())
    return reply


def _maaend_entries(doc) -> list[tuple[str, dict]]:
    """[(uid, node)] of the MaaEnd scripts (type MaaEndConfig) in scripts.yaml's {order, data}."""
    return [(str(e.get("uid") or ""), n) for e, n in mastercfg.iter_nodes(doc)
            if mastercfg.TYPE_KIND.get(str(e.get("type") or "")) == "MaaEnd"]


def _audit(sid: str, node: dict) -> dict:
    upd = node.get("Update") if isinstance(node.get("Update"), dict) else {}
    gaps = mastercfg.check_maaend_preupdate(scripts={sid or "maaend": node})
    return {"found": True, "script_id": sid, "takeover": upd.get("TakeoverEnabled"),
            "channel": upd.get("Channel"), "ok": not gaps, "gaps": gaps}


_NOT_FOUND = {"found": False, "script_id": "", "takeover": None, "channel": None, "ok": False,
              "gaps": ["终末地开跑前由调度程序接管更新：调度程序里没有 MaaEnd 这个脚本"]}


def inspect_yaml_text(text: str, *, name: str = "scripts.yaml") -> dict:
    """Parse `scripts.yaml` text ({order, data}) and return structured MaaEnd pre-update audit info."""
    hits = _maaend_entries(mastercfg.loads(text.lstrip("\ufeff")))
    if len(hits) > 1:
        return {**_NOT_FOUND, "gaps": [f"{name} 里 MaaEnd 脚本有 {len(hits)} 个，不知道该看哪个"]}
    return _audit(*hits[0]) if hits else dict(_NOT_FOUND)


def inspect_scripts_dict(scripts: dict) -> dict:
    """Audit live `/api/scripts/get` data dict without writing anything."""
    for sid, node in (scripts or {}).items():
        if isinstance(node, dict) and str((node.get("Info") or {}).get("Name") or "").lower() == "maaend":
            return _audit(str(sid), node)
    return dict(_NOT_FOUND)


def patch_yaml_text(text: str) -> str:
    """MaaEnd's `Update.TakeoverEnabled` -> true and `Update.Channel` -> beta in scripts.yaml.

    A value that is there is replaced in place (mastercfg.set_scalar: only its characters change);
    a missing one is added through a ruamel round trip. Either way the result must read back as
    the original with exactly those two values set, or nothing is written.
    """
    before = mastercfg.loads(text.lstrip("\ufeff"))
    hits = _maaend_entries(before)
    if len(hits) != 1:
        raise ValueError(f"scripts.yaml 里 MaaEnd 脚本有 {len(hits)} 个，预期恰好 1 个")
    sid = hits[0][0]
    expected = copy.deepcopy(before)
    upd = expected["data"][sid].setdefault("Update", {})
    if not isinstance(upd, dict):
        raise ValueError("scripts.yaml 里 MaaEnd 的 Update 不是一组设置")
    upd["TakeoverEnabled"] = WANT_TAKEOVER
    upd["Channel"] = WANT_CHANNEL
    patched = text
    try:
        for key, want in (("TakeoverEnabled", WANT_TAKEOVER), ("Channel", WANT_CHANNEL)):
            patched = mastercfg.set_scalar(patched, ("data", sid, "Update", key), want)
    except KeyError:
        patched = _round_trip_set(text, sid)
    if mastercfg.loads(patched.lstrip("\ufeff")) != expected:
        raise ValueError("修改后的 scripts.yaml 校验发现非 Update 字段发生意外变化，已中止写入")
    return patched


def _round_trip_set(text: str, sid: str) -> str:
    """The two Update values set through ruamel's round trip (comments and order kept), for an
    Update block or key that is not there yet."""
    import io  # noqa: PLC0415
    bom = text.startswith("\ufeff")
    body = text[1:] if bom else text
    crlf = "\r\n" in body
    y = mastercfg._rt()
    doc = y.load(body.replace("\r\n", "\n") if crlf else body)
    node = doc["data"][sid]
    if "Update" not in node or node["Update"] is None:
        node["Update"] = {}
    node["Update"]["TakeoverEnabled"] = WANT_TAKEOVER
    node["Update"]["Channel"] = WANT_CHANNEL
    buf = io.StringIO()
    y.dump(doc, buf)
    out = buf.getvalue().replace("\n", "\r\n") if crlf else buf.getvalue()
    return ("\ufeff" + out) if bom else out


def apply_yaml_file(path: Path, *, hardlock_file: Path = DEFAULT_HARDLOCK) -> dict:
    """Back up (the relay's backup folder) and atomically patch `scripts.yaml` (refuses while hardlocked)."""
    if why := check_hardlock(hardlock_file):
        raise PermissionError(f"{why}，禁止写入 {path}")
    # 以 newline="" 保留原文件 CRLF 换行符，避免落盘后丢失 Windows 换行格式
    with path.open("r", encoding="utf-8", newline="") as fh:
        raw = fh.read()
    before = inspect_yaml_text(raw, name=path.name)
    if before["ok"]:
        return {**before, "changed": False, "backup": ""}
    patched = patch_yaml_text(raw)
    backup = backup_file(path, "maaend-preupdate", hardlock_file.parent)
    atomic_write_text(path, patched, newline="")
    with path.open("r", encoding="utf-8", newline="") as fh:
        after = inspect_yaml_text(fh.read(), name=path.name)
    if not after["ok"]:
        raise RuntimeError(f"写入后回读校验未通过：{after['gaps']}")
    return {**after, "changed": True, "backup": str(backup)}


def apply_via_api(*, hardlock_file: Path = DEFAULT_HARDLOCK, post=None) -> dict:
    """Update MaaEnd's Update.TakeoverEnabled/Channel through live AUTO-MAS API."""
    if why := check_hardlock(hardlock_file):
        raise PermissionError(f"{why}，禁止修改运行中的 AUTO-MAS")
    post = post or _mas_post
    scripts = post("/api/scripts/get").get("data") or {}
    before = inspect_scripts_dict(scripts)
    if not before["found"]:
        raise RuntimeError("AUTO-MAS 里找不到 MaaEnd 脚本")
    if before["ok"]:
        return {**before, "changed": False}
    post("/api/scripts/update", {
        "scriptId": before["script_id"],
        "data": {"Update": {"TakeoverEnabled": WANT_TAKEOVER, "Channel": WANT_CHANNEL}},
    })
    after = inspect_scripts_dict(post("/api/scripts/get").get("data") or {})
    if not after["ok"]:
        raise RuntimeError(f"API 写入后回读未生效：{after['gaps']}")
    return {**after, "changed": True}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check or fix MaaEnd Update.TakeoverEnabled / Channel (R-02).")
    ap.add_argument("--file", type=Path, default=DEFAULT_SCRIPTS_YAML, help="Path to scripts.yaml")
    ap.add_argument("--api", action="store_true", help="Read/write through live AUTO-MAS HTTP API")
    ap.add_argument("--apply", action="store_true", help="Apply the fix (default is read-only check)")
    ap.add_argument("--hardlock-file", type=Path, default=DEFAULT_HARDLOCK, help="Refuse --apply if this file exists")
    ap.add_argument("--json", action="store_true", help="Print JSON result")
    args = ap.parse_args(argv)

    try:
        if args.apply:
            res = apply_via_api(hardlock_file=args.hardlock_file) if args.api else apply_yaml_file(
                args.file, hardlock_file=args.hardlock_file
            )
        elif args.api:
            res = inspect_scripts_dict(_mas_post("/api/scripts/get").get("data") or {})
        else:
            res = inspect_yaml_text(args.file.read_text(encoding="utf-8"), name=args.file.name)
    except PermissionError as exc:
        print(f"LOCKED: {exc}", file=sys.stderr)
        return 4
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        status = "OK" if res["ok"] else "BROKEN"
        print(
            f"[{status}] MaaEnd({res.get('script_id') or '?'}) "
            f"Update.TakeoverEnabled={res.get('takeover')!r} Channel={res.get('channel')!r}"
        )
        for g in res.get("gaps") or []:
            print(f"  - {g}")
        if res.get("backup"):
            print(f"  backup: {res['backup']}")
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
