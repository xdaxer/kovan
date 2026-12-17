"""Ortak test yardımcıları. Sabit anahtarlar yalnız test verisidir."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from kovan.sozlesme import Clock, Identity


@contextmanager
def temp_root():
    with TemporaryDirectory() as name:
        root = Path(name)
        for path in ("etc/kovan", "run", "var/lib/kovan", "var/lib/kovan/keys",
                     "var/lib/kovan/gelen", "var/lib/kovan/giden"):
            (root / path).mkdir(mode=0o700, parents=True)
        yield root


class FakeClock(Clock):
    def __init__(self, wall_ms=1_767_225_600_000, monotonic=0.0):
        self.wall = wall_ms
        self.mono = monotonic

    def wall_ms(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += round(seconds * 1000)
        self.mono += seconds


def identities() -> tuple[Identity, Identity]:
    """Sabit sunucu ve istemci, bu sırayla."""
    from kovan.kripto import identity_from_seeds

    return (identity_from_seeds(b"A" * 32, b"a" * 32),
            identity_from_seeds(b"B" * 32, b"b" * 32))


ID = "00000000-0000-4000-8000-000000000001"
OTHER_ID = "00000000-0000-4000-8000-000000000002"
HEX = "0" * 64
REF = {"id": ID, "seq": 1, "digest": HEX}
SCHEMA = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
TOOL = {"name": "saat", "description": "UTC", "schema": SCHEMA, "otomatik_izinli": False}
DATA = {
    "msg": {"thread": ID, "subject": "Konu", "text": "İleti", "reply_to": None},
    "relay.msg": {"reply_to": ID, "text": "Yanıt"},
    "tool.list": {"rev": HEX, "tools": [TOOL]},
    "tool.call": {"name": "saat", "rev": HEX, "args": {}, "thread": None},
    "tool.result": {"call_id": ID, "status": "ok", "stdout": "", "stderr": "",
                    "exit": 0, "ms": 0, "cut": False},
    "file.offer": {"name": "a", "size": 1, "sha256": HEX, "chunk": 65536,
                   "kind": "code", "mime": "text/plain", "thread": None},
    "file.chunk": {"file_id": ID, "offset": 0, "bytes": "YQ",
                   "sha256": "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb"},
    "file.done": {"file_id": ID, "size": 1, "sha256": HEX},
    "ack": {"ref": REF},
    "file.ack": {"ref": REF, "file_id": ID, "next": 0, "complete": False},
    "nack": {"ref": REF, "code": "schema", "expected": 2},
    "error": {"code": "internal"},
}

# Ham tel örnekleri yalnız biçim denetimi içindir.
GOOD_WIRE = {
    "hello": (b'{"challenge":"' + b'A' * 43 + b'","dst":"' + b'0' * 64 +
              b'","eph":"' + b'B' * 42 + b'A","role":"client","src":"' +
              b'1' * 64 + b'","type":"hello","v":1}'),
    "auth": (b'{"role":"server","sid":"' + b'2' * 64 + b'","sig":"' +
             b'A' * 86 + b'","type":"auth","v":1}'),
    "box": b'{"ct":"' + b'A' * 23 + b'","ctr":1,"sid":"' + b'2' * 64 + b'","type":"box","v":1}',
}
BAD_WIRE = {
    "hello": GOOD_WIRE["hello"].replace(b'client', b'peer'),
    "auth": GOOD_WIRE["auth"].replace(b'AA"', b'A="'),
    "box": GOOD_WIRE["box"].replace(b'"ctr":1', b'"ctr":0'),
}


def body(kind="msg", **changes):
    """Her çağrıda bağımsız bir gövde. Varsayılan yön istemciden sunucuya."""
    from copy import deepcopy

    control = kind in ("ack", "file.ack", "nack", "error")
    value = {
        "v": 1, "type": kind, "seq": 0 if control else 1, "ts": 0,
        "id": ID if kind == "msg" else OTHER_ID,
        "stream": "41ea06924c606d2b97fc5994d55d902430ca2205aa779005db0564713e923e9a",
        "src": "ec07fc5f2384eb11bef0bc4ee2ff7524bc9d55560b338bde5cd913b73615dd39",
        "dst": "1c8a5c131bd80a7c4fdecb672f336f29dfa84c21adb2473df3821e5a5e73add2",
        "data": deepcopy(DATA[kind]),
    }
    return {**value, **changes}
