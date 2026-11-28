#!/opt/homebrew/bin/python3
"""Talk to AUTO-MAS's backend directly, from here, over Tailscale.

The Electron window is a shell over a FastAPI backend. Driving that API instead
of the UI removes three problems at once: no screenshots to read, no
coordinates to guess, and no stop-edit-restart dance - the API writes through
the running backend, so there is no in-memory copy left to clobber the file.

Verified 2026-08-23: reachable at http://<host>:36163 over Tailscale, no
authentication, port unchanged across a reboot. It binds 0.0.0.0, so it is an
unauthenticated control plane for anything that can route to the machine;
that is acceptable on Tailscale and would not be on an untrusted network.

    scripts/mac/mas-api.py paths                 # every endpoint
    scripts/mac/mas-api.py get /api/info/get/overview
    scripts/mac/mas-api.py get /api/scripts/get

Three things that cost real time on 2026-08-26, written down so they do not
again:

* **Every endpoint is POST.** A GET returns `Method Not Allowed`, including on
  things that read (`/api/scripts/get`, `/api/queue/get`).
* **`ValueError: 配置已锁定, 无法修改`** means a task is running - the config is
  read-only for its duration. The fix is to `POST /api/dispatch/stop` and wait
  for AUTO-MAS to go idle, **not** to retry: that day it was retried eighteen
  times and failed every one. Verified afterwards that a write succeeds
  immediately once nothing is running.
* **`Config.json`'s `Data.Stage` is JSON inside a JSON string** - `json.loads`
  it twice or you get `TypeError: string indices must be integers`.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

_LIB_DIR = str(Path(__file__).resolve().parent / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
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
    import host_env as _host_env  # 游戏机地址与端口的唯一出处（lib/host_env.py）
except ImportError:
    class _host_env:  # 单独拷走缺 lib/ 时的默认值回退（与 lib/host_env.py 一致）
        DEFAULT_GAME_HOST = "100.65.39.119"
        DEFAULT_MAS_PORT = 36163
        _ASCII_WS = " \t\n\r\v\f"

        @classmethod
        def game_host(cls) -> str:
            return (os.environ.get("ARK_HOST") or "").strip(cls._ASCII_WS) or cls.DEFAULT_GAME_HOST

        @classmethod
        def mas_port(cls) -> int:
            raw = (os.environ.get("ARK_MAS_PORT") or "").strip(cls._ASCII_WS)
            if not (raw.isascii() and raw.isdigit() and len(raw) <= 5):
                return cls.DEFAULT_MAS_PORT
            port = int(raw)
            return port if 1 <= port <= 65535 else cls.DEFAULT_MAS_PORT

        @classmethod
        def mas_base(cls, host=None) -> str:
            return f"http://{host or cls.game_host()}:{cls.mas_port()}"


# 地址与端口统一由 lib/host_env.py 给出：认 ARK_HOST / ARK_MAS_PORT，没设、为空或端口写错都回落默认值
HOST = _host_env.game_host()
PORT = str(_host_env.mas_port())
BASE = _host_env.mas_base(HOST)


def call(path, body=None, method="POST"):
    # 第 1 层北京时间断电硬锁：08:40–08:45 严禁调用游戏机 AUTO-MAS 接口（RC=78）
    _pcg.guard_or_exit(1, "mas-api.py")
    data = json.dumps(body or {}).encode("utf-8") if method == "POST" else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        # FastAPI puts the reason a request was rejected in the body - which
        # field, what it expected. Raising instead of showing that turns a
        # one-line fix into guesswork; 422 is the normal way this API says
        # "your shape is wrong".
        body = e.read().decode("utf-8", "replace")
        try:
            return {"__status": e.code, "__detail": json.loads(body)}
        except json.JSONDecodeError:
            return {"__status": e.code, "__body": body[:1000]}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"__raw": raw[:2000]}


def spec():
    # 第 1 层北京时间断电硬锁：08:40–08:45 严禁连接游戏机（RC=78）
    _pcg.guard_or_exit(1, "mas-api.py")
    with urllib.request.urlopen(BASE + "/openapi.json", timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


SECRET_HINT = ("key", "cdk", "secret", "token", "password", "passwd", "sendkey",
               "webhook", "cookie", "authorization")


def redact(o):
    """Blank anything whose key looks like a credential.

    Printing a whole settings blob leaked a WeCom secret and a MirrorChyan CDK
    into a transcript on 2026-08-24. A dump helper that cannot be trusted with
    a config file is not a helper.
    """
    if isinstance(o, dict):
        return {k: ("<已隐去>" if any(h in k.lower() for h in SECRET_HINT) and o[k]
                    else redact(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact(v) for v in o]
    return o


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    # 第 1 层北京时间断电硬锁：非帮助命令在 08:40–08:45 立即拦截返回 78
    _pcg.guard_or_exit(1, "mas-api.py")
    cmd = argv[0]
    if cmd == "paths":
        d = spec()
        comps = (d.get("components") or {}).get("schemas") or {}
        for p in sorted(d.get("paths") or {}):
            for m, op in d["paths"][p].items():
                if m not in ("get", "post"):
                    continue
                rb = ((op.get("requestBody") or {}).get("content", {})
                      .get("application/json", {}).get("schema", {}))
                need = ""
                if "$ref" in rb:
                    sch = comps.get(rb["$ref"].split("/")[-1], {})
                    if sch.get("required"):
                        need = "  需要: " + ",".join(sch["required"])
                print(f"{m.upper():5} {p:52} {op.get('summary','')}{need}")
        return 0
    if cmd in ("get", "post"):
        path = argv[1]
        body = json.loads(argv[2]) if len(argv) > 2 else {}
        raw = call(path, body, "POST")
        show = raw if "--raw" in argv else redact(raw)
        print(json.dumps(show, ensure_ascii=False, indent=1))
        # call() turns an HTTP error into a printable dict; the exit code still has to fail.
        return 1 if isinstance(raw, dict) and "__status" in raw else 0
    print(f"未知命令: {cmd}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
