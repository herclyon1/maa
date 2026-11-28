#!/opt/homebrew/bin/python3
"""Publish the relay's current manifest, its files as one bundle, and latest.json to the COS bucket.

    scripts/mac/publish-cos.py            # after make-manifest.py: PUT relay/<version>/{manifest.json,bundle.zip} and relay/latest.json
    scripts/mac/publish-cos.py --check    # GET latest.json and say which version the machine would see

The machine's self-update (relay/ark_relay/features/selfupdate.py) asks this bucket first:
latest.json (a hundred bytes), then relay/<version>/manifest.json, then the bundle -
every file in it verified against the manifest's SHA-1, so a wrong or half-written
object can only mean "COS has nothing", never wrong code. The four GitHub doors stay
as the fallback. Written 2026-09-18 after a manifest pushed at 02:31 was still the old
one on the machine's jsDelivr node at 08:45.

Credentials: COS_* in ~/.config/ark/push.env (the same bucket the evidence goes to).
The bucket's lifecycle rule (30 days, since 2026-09-23) excludes relay/ with
PrefixNotEquals, so nothing published here ever expires; latest.json still carries
`uploaded` so the age of a deploy is visible.
"""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve()
ROOT = _HERE.parents[2] if len(_HERE.parents) > 2 else _HERE.parent
sys.path.insert(0, str(ROOT / "relay"))
_MAC_LIB = str(_HERE.parent / "lib")
if _MAC_LIB not in sys.path:
    sys.path.insert(0, _MAC_LIB)
try:
    import powercut_guard as _pcg
except ImportError:
    class _pcg:  # 单独拷走缺 lib/ 时仍保留 fail-closed 北京 08:40–08:45 断电硬锁
        @staticmethod
        def guard_or_exit(tier: int = 1, caller: str = "") -> None:
            import datetime as _dt  # noqa: PLC0415
            import re as _re  # noqa: PLC0415

            tz = _dt.timezone(_dt.timedelta(hours=8), "CST")
            raw = os.environ.get("ARK_CLOCK_OVERRIDE", "").strip()
            try:
                if not raw:
                    cur = _dt.datetime.now(tz=tz)
                elif m := _re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", raw):
                    cur = _dt.datetime.now(tz=tz).replace(
                        hour=int(m.group(1)), minute=int(m.group(2)), second=int(m.group(3) or 0), microsecond=0,
                    )
                else:
                    p = _dt.datetime.fromisoformat(_re.sub(r"Z$", "+00:00", raw.replace(" ", "T")))
                    cur = p.replace(tzinfo=tz) if p.tzinfo is None else p.astimezone(tz)
            except ValueError:
                print(f"{caller}: 断电硬锁解析模拟时钟失败，拒绝放行（RC=78）", file=sys.stderr)
                raise SystemExit(78) from None
            sec = cur.hour * 3600 + cur.minute * 60 + cur.second
            lo, hi = ((8 * 3600 + 22 * 60, 8 * 3600 + 46 * 60 + 59) if tier == 2
                      else (8 * 3600 + 40 * 60, 8 * 3600 + 45 * 60 + 59))
            if lo <= sec <= hi:
                print(f"{caller}: 拒绝操作——当前北京时间 {cur:%H:%M:%S} 处于第 {tier} 层断电保护窗口（RC=78）",
                      file=sys.stderr)
                raise SystemExit(78)

try:
    import host_env as _host_env  # 游戏机地址的唯一出处（lib/host_env.py）
except ImportError:
    class _host_env:  # 单独拷走缺 lib/ 时的默认值回退（与 lib/host_env.py 一致）
        DEFAULT_GAME_HOST = "100.65.39.119"
        _ASCII_WS = " \t\n\r\v\f"

        @classmethod
        def game_host(cls) -> str:
            return (os.environ.get("ARK_HOST") or "").strip(cls._ASCII_WS) or cls.DEFAULT_GAME_HOST

try:
    from ark_relay.features.evidence import Cos
    from ark_relay.features.selfupdate import COS_BUNDLE, COS_LATEST, COS_PREFIX
except ImportError:
    Cos = None  # type: ignore[assignment]
    COS_BUNDLE, COS_LATEST, COS_PREFIX = "bundle.zip", "latest.json", "relay"


RELAY = ROOT / "relay"


def _env() -> dict:
    p = Path.home() / ".config" / "ark" / "push.env"
    out = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def _client() -> Cos:
    if Cos is None:
        raise SystemExit("找不到 relay/ark_relay 模块（请从仓库内运行 publish-cos.py）")
    e = _env()
    missing = [k for k in ("COS_SECRET_ID", "COS_SECRET_KEY", "COS_BUCKET", "COS_REGION") if not e.get(k)]
    if missing:
        raise SystemExit(f"~/.config/ark/push.env 缺 {', '.join(missing)}")
    return Cos(e["COS_SECRET_ID"], e["COS_SECRET_KEY"], e["COS_BUCKET"], e["COS_REGION"], prefix=COS_PREFIX)


# Waits between tries of one PUT. On 2026-10-05 two deploys in a row lost the
# bundle PUT (594 KB): 「EOF occurred in violation of protocol」 at 22:3x and
# 「HTTP Error 400」 at 22:4x (its body was not kept, so COS's own reason is
# unknown; it is printed from now on). The same upload by hand minutes later
# went through both times (18.9 s and 57.4 s). One try was the whole budget,
# so a passing failure left the boot-time door on the old version.
_PUT_WAITS = (5, 15, 30)


def _put(cos: Cos, key: str, data: bytes, ctype: str) -> None:
    full = f"{cos.prefix}/{key}"
    url = f"https://{cos.host}/" + urllib.parse.quote(full, safe="/")
    for n, wait in enumerate((*_PUT_WAITS, None), 1):
        # Signed afresh each try: a retry must not ride on an old signature.
        req = urllib.request.Request(url, data=data, method="PUT",
                                     headers={"Authorization": cos.authorization("PUT", full),
                                              "Content-Type": ctype, "Content-Length": str(len(data))})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                r.read()
            if n > 1:
                print(f"  COS：{key} 第 {n} 次上传成功", file=sys.stderr)
            return
        except urllib.error.HTTPError as exc:
            body = exc.read()[:300].decode("utf-8", "replace")
            if exc.code in (401, 403) or wait is None:
                raise RuntimeError(f"{key} 上传失败 HTTP {exc.code}：{body}") from None
            why = f"HTTP {exc.code}：{body}"
        except (urllib.error.URLError, OSError) as exc:
            if wait is None:
                raise RuntimeError(f"{key} 上传失败：{exc!r}") from None
            why = repr(exc)
        print(f"  COS：{key} 第 {n} 次上传没成（{why}），{wait} 秒后重试", file=sys.stderr)
        time.sleep(wait)


def _get(cos: Cos, key: str) -> bytes | None:
    full = f"{cos.prefix}/{key}"
    url = f"https://{cos.host}/" + urllib.parse.quote(full, safe="/")
    req = urllib.request.Request(url, headers={"Authorization": cos.authorization("GET", full)})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def stale_files(manifest: dict) -> list[str]:
    """Files whose bytes on disk no longer match the manifest's SHA-1."""
    return [rel for rel, sha in sorted(manifest["files"].items())
            if not (RELAY / rel).is_file()
            or hashlib.sha1((RELAY / rel).read_bytes()).hexdigest() != sha]


# 默认地址只在 lib/host_env.py 写一份，这里沿用原名字给旧引用用
DEFAULT_GAME_HOST = _host_env.DEFAULT_GAME_HOST
_LAST_PROBE = [""]


def _pending_deploy_path() -> Path:
    return Path(os.environ.get("ARK_PENDING_DEPLOY") or (Path.home() / ".cache/ark-relay/pending_deploy.json"))


def _record_pending_deploy(ver: int) -> None:
    p = _pending_deploy_path()
    lock_p = p.with_name(p.name + ".lock")
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    sha = ""
    try:
        r = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            sha = (r.stdout or "").strip()
    except OSError:
        pass
    entry = {
        "version": str(ver),
        "commit": sha,
        "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with open(lock_p, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            items = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
            if not isinstance(items, list):
                items = []
        except (OSError, ValueError):
            items = []
        items = [x for x in items if str(x.get("version") or "") != str(ver)]
        items.append(entry)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)


def _online_check(manifest_ver: int) -> "str | None":
    """Refuse standalone COS publish while the game PC is online and not yet running `manifest_ver`.

    Returns None to allow publishing (machine offline, or already running `manifest_ver` /
    `<manifest_ver>-N` so a retry after COS upload jitter is permitted), or an error string
    to refuse (fail-closed if TCP 22 is reachable and SSH cannot prove `manifest_ver` is live).
    """
    # 第 1 层北京时间断电硬锁：08:40–08:45 严禁对游戏机发起 TCP/SSH 探活（RC=78）
    _pcg.guard_or_exit(1, "publish-cos.py")
    host = _host_env.game_host()
    try:
        with socket.create_connection((host, 22), timeout=2):
            pass
    except OSError:
        _LAST_PROBE[0] = "offline"
        print(f"已核实游戏机 {host} 离线，仅发 COS 供下次开机自更新")
        return None
    try:
        r = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
             f"Administrator@{host}", r'type "C:\Program Files\ArkRelay\current.txt"'],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        _LAST_PROBE[0] = "online_error"
        return (f"游戏机 {host} 当前在线，但核验运行版本失败（{type(exc).__name__}），"
                "严禁跳过上机直接发 COS；重启中继不影响在跑队列，请直接跑 scripts/mac/deploy-relay.sh")
    cur = (r.stdout or "").strip()
    if r.returncode == 0 and cur and cur.split("-", 1)[0] == str(manifest_ver):
        _LAST_PROBE[0] = "online_same"
        print(f"已核实游戏机 {host} 已在运行 v{manifest_ver}（{cur}），允许补发 COS")
        return None
    _LAST_PROBE[0] = "online_behind"
    shown = cur or f"未知（SSH 退出码 {r.returncode}）"
    return (f"游戏机 {host} 当前在线且尚未装上 v{manifest_ver}（机上 {shown}），"
            "严禁跳过上机直接发 COS；重启中继不影响在跑队列，请直接跑 scripts/mac/deploy-relay.sh")


USAGE = """usage: scripts/mac/publish-cos.py            publish relay/ as it is on disk (manifest, bundle, latest.json)
       scripts/mac/publish-cos.py --check    only say which version COS gives the machine"""


def main(argv: list[str]) -> int:
    _LAST_PROBE[0] = ""
    # Only no argument publishes; any other argument must be --check (--help once published a branch).
    args = list(argv)
    if args and args != ["--check"]:
        print(USAGE)
        return 0 if args in (["--help"], ["-h"]) else 2
    if "--check" in argv:
        cos = _client()
        try:
            reason = cos.probe()
        except OSError as exc:      # URLError is an OSError; probe() raises a failed connection (11-08)
            reason = f"连不上 COS（{getattr(exc, 'reason', exc)}）"
        if reason:
            print(f"✗ {reason}")
            return 1
        data = _get(cos, COS_LATEST)
        print("COS latest.json:", data.decode() if data else "（没有）")
        return 0
    manifest = json.loads((RELAY / "manifest.json").read_text(encoding="utf-8"))
    ver = int(manifest["version"])
    if os.environ.get("ARK_FROM_DEPLOY_RELAY") != "1":
        if block := _online_check(ver):
            print(f"✗ {block}")
            return 1
    cos = _client()
    try:
        reason = cos.probe()
    except OSError as exc:      # URLError is an OSError; probe() raises a failed connection (11-08)
        reason = f"连不上 COS（{getattr(exc, 'reason', exc)}）"
    if reason:
        print(f"✗ {reason}")
        return 1
    # The machine drops the whole bundle when one file it needs is off by a byte
    # (selfupdate._cos_bundle). Until 2026-09-29 deploy-relay.sh emptied
    # RELEASE-NOTES.md before calling this, so every bundle it published carried
    # an empty file under the filled file's hash - invisible while the machine
    # got the code over ssh, fatal for one that was off and had to fetch it.
    if bad := stale_files(manifest):
        print(f"✗ 这些文件和清单对不上，不发：{', '.join(bad)}（先跑 relay/make-manifest.py）")
        return 1
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in sorted(manifest["files"]):
            z.write(RELAY / rel, rel)
    bundle = buf.getvalue()
    t0 = time.time()
    # Order matters: the version directory first, latest.json last - a machine
    # that reads latest.json must find everything it points at already there.
    _put(cos, f"{ver}/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"), "application/json")
    _put(cos, f"{ver}/{COS_BUNDLE}", bundle, "application/zip")
    latest = {"version": ver, "uploaded": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "files": len(manifest["files"]), "bundle_bytes": len(bundle)}
    _put(cos, COS_LATEST, json.dumps(latest).encode("utf-8"), "application/json")
    back = _get(cos, COS_LATEST)
    ok = back is not None and json.loads(back).get("version") == ver
    print(f"{'✓' if ok else '✗'} COS：v{ver}，{len(manifest['files'])} 个文件，bundle {len(bundle) / 1024:.0f} KB，"
          f"{time.time() - t0:.1f} 秒{'，回读一致' if ok else '，回读不一致！'}")
    if ok and os.environ.get("ARK_FROM_DEPLOY_RELAY") != "1" and _LAST_PROBE[0] == "offline":
        _record_pending_deploy(ver)
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except RuntimeError as exc:
        print(f"✗ COS 没推上：{exc}")
        sys.exit(1)
