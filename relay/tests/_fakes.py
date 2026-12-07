"""Shared stand-ins for relay/tests: each was copied verbatim into several test files
(pywin32 stubs, recording notifiers, log grabbers, fake HTTP responses). A test file
imports the one it needs under its old local name: `from _fakes import Notes2 as Notes`."""
from __future__ import annotations

import io
import json
import logging
import sys
import types


class _Any:
    def __init__(self, *a, **k): pass
    def __call__(self, *a, **k): return _Any()
    def __getattr__(self, _): return _Any()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeCos:
    prefix = "relay"
    host = "bucket.cos.ap-shanghai.myqcloud.com"

    def __init__(self, objects):
        self.objects = objects
        self.got = []

    def authorization(self, *a, **k):
        return "sig"


class FakeHb:
    def __init__(self, *a, **k):
        pass

    def cos_beat(self, bye=False):
        return True

    def loop(self, stop):
        return None

    def watch(self):
        pass


_BUCKETS: list = []


def mem_bucket(cls):
    """标在内存假桶类上：wire.cos_get 读到这种桶时直接从桶里取（返回约定同真读：有给字节、没有给 None、出错给原因），
    其余桶照走真的签名读。只换掉网络这一层，读 cmd/* 的其余流程走真代码。"""
    from ark_relay.features.phone_parts import wire  # noqa: PLC0415
    if not _BUCKETS:
        real = wire.cos_get

        def get(cos, key, timeout):
            if not isinstance(cos, tuple(_BUCKETS)):
                return real(cos, key, timeout)
            try:
                return cos.get_object(key, timeout=timeout), ""
            except Exception as exc:  # noqa: BLE001 - 同真读：出错只回原因
                return None, str(exc) or type(exc).__name__
        wire.cos_get = get
    _BUCKETS.append(cls)
    return cls


class Grab(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class Grab2(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.recs = []

    def emit(self, record):
        self.recs.append((record.levelno, record.getMessage()))


class Lines(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class Log:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def exception(self, *a, **k): pass


class Notes:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", **kw):
        self.sent.append((title, body))
        return []


class Notes2:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", **kw):
        self.sent.append((title, body, kw.get("alert", False)))
        return []


class Notes3:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", alert=False, **kw):
        self.sent.append((title, body, alert))
        return []


class Notes4:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", **kw):
        self.sent.append((title, kw.get("alert", False)))
        return []


class Notes5:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", **kw):
        self.sent.append((title, body, kw.get("alert", False)))
        return []

    def went_to_group(self):
        return True


class Notes6:
    def __init__(self):
        self.sent = []

    def send(self, title, body="", **kw):
        self.sent.append((title, body))
        return False


class Pushes:
    def __init__(self):
        self.sent = []

    def send(self, title, body, **k):
        self.sent.append((title, body))
        return []


class Refuses:
    """errwatch's notifier: the group refuses, so whatever it queues stays queued."""
    def send_group(self, title, body, **_kw):
        return ["企业微信机器人：拒收"]

    def send(self, title, body, **kw):
        return ["拒收"]


class Rows(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.rows = []

    def emit(self, record):
        self.rows.append((record.levelname, record.getMessage()))


class WWOneTimeTask:
    def run(self):
        pass

    def tr(self, msg):          # ok-script's translation, English here
        return msg


class _Any2(type):
    """A stand-in upstream class: any method the overlay reads exists and does nothing."""
    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def anything(self, *a, **kw):
            return None
        return anything


class _FakeInboxCos:
    prefix = "relay"
    host = "bucket.cos.ap-shanghai.myqcloud.com"

    def authorization(self, method, key):
        return f"sig {method} {key}"


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


class _LogGrab(logging.Handler):
    def __init__(self, level: int = logging.DEBUG):
        super().__init__(level)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def at(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno == level]


class _NoSource:
    """A record source with nothing new."""
    def fetch(self, seen):
        return []


class _Notifier:
    channels = ["企业微信机器人"]

    def __init__(self):
        self.sent = []

    def send(self, title, body, *, alert=False, daily=False, **_kw):
        self.sent.append((title, body, alert))
        return []


class _R(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Resp:
    def __init__(self, obj):
        self._raw = json.dumps(obj, ensure_ascii=False).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Resp2(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Stub(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Any


def _module(name, **attrs):
    """Put a module with exactly these attributes in sys.modules (run_parts takes it out again)."""
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


def _resp(obj):
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")

    class _R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    return _R(raw)


def _stub_win32(*names: str) -> None:
    """Stand-ins for the Windows-only modules the relay imports (pywin32, wmi, ...) on the Mac:
    any attribute of one is a callable returning another stand-in. setdefault: a module already
    in sys.modules stays; run_parts drops what a part added once the part is over."""
    import types

    class _Any:
        def __init__(self, *a, **k): pass
        def __call__(self, *a, **k): return _Any()
        def __getattr__(self, _): return _Any()

    class _Stub(types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return _Any

    for name in names:
        sys.modules.setdefault(name, _Stub(name))
