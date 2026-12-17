"""Kovan v1 kanonik JSON ve kapalı tel şemaları."""

import base64
import hashlib
import json
import re
import signal
import unicodedata

from .sozlesme import (
    ERROR_CODES, GAP, HASH_MISMATCH, PERMANENT, SCHEMA, TEMPORARY, TOO_LARGE,
    Fault, Obj, Raw,
)

MAX_INT = 2**53 - 1
MAX_BOX = 2**21
MAX_PLAIN = 1572864
MAX_CHUNK = 2**20
MAX_CTR = 2**24
CONTROL = frozenset({"ack", "file.ack", "nack", "error"})
PERSISTENT = frozenset({"msg", "relay.msg", "tool.list", "tool.call", "tool.result",
                        "file.offer", "file.chunk", "file.done"})

_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
_HEX = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
_PARAM = re.compile(r"[a-z][a-z0-9_]{0,31}")
_TOKEN = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*"
_MIME = re.compile(_TOKEN + "/" + _TOKEN)
_BREAKS = re.compile(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _require(condition, field=None):
    if not condition:
        raise Fault(SCHEMA, field)


def _limit(size, maximum):
    if size > maximum:
        raise Fault(TOO_LARGE)


def _integer(n, low=0, high=MAX_INT):
    _require(type(n) is int and low <= n <= high)


def _profile(value, depth, left):
    # Her JSON değeri bir düğüm, her nesne veya dizi bir iç içelik düzeyi.
    _require(left > 0)
    left -= 1
    if type(value) in (list, dict):
        _require(depth < 16 and len(value) <= left)
        children = value
        if isinstance(value, dict):
            for key in value:
                _require(type(key) is str and _KEY.fullmatch(key))
            children = value.values()
        for child in children:
            left = _profile(child, depth + 1, left)
    elif type(value) is int:
        _integer(value, -MAX_INT)
    else:
        _require(value is None or type(value) in (str, bool))
    return left


def canonical(value: object) -> Raw:
    _profile(value, 0, 16384)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except UnicodeError:
        raise Fault(SCHEMA) from None


def _object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _reject(token):
    raise Fault(SCHEMA)


def _parse_int(token):
    _require(len(token) <= 17)
    return int(token)


def decode(data: Raw, limit: int, strict: bool = True) -> Obj:
    _require(type(data) is bytes)
    _limit(len(data), limit)
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_object,
                         parse_constant=_reject, parse_float=_reject, parse_int=_parse_int)
    except (ValueError, RecursionError):
        raise Fault(SCHEMA) from None
    _require(type(obj) is dict)
    encoded = canonical(obj)
    _require(not strict or data == encoded)
    return obj


def b64(raw: Raw) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def unb64(text: str, size: int | None = None) -> Raw:
    _require(type(text) is str)
    if size is not None:
        _require(len(text) == (size * 4 + 2) // 3)
    _require(len(text) % 4 != 1 and re.fullmatch("[A-Za-z0-9_-]*", text))
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    _require((size is None or len(raw) == size) and b64(raw) == text)
    return raw


def _fields(obj, names):
    _require(type(obj) is dict and obj.keys() == set(names.split()))


def _match(pattern, text):
    _require(type(text) is str and pattern.fullmatch(text))


def _text(text, low, high, *, line=False, visible=False):
    _require(type(text) is str)
    size = len(text.encode())
    _limit(size, high)
    _require(size >= low and not (line and _BREAKS.search(text)))
    if visible:
        _require(any(unicodedata.category(c)[0] in "LNPS" for c in text))


def box_ciphertext(frame: Obj) -> Raw:
    """Doğrulanan ct'yi döndür, büyük parçaların Base64'ünü iki kez çözme."""
    _fields(frame, "v type sid ctr ct")
    _integer(frame["v"], 1, 1)
    _require(frame["type"] == "box")
    _match(_HEX, frame["sid"])
    _integer(frame["ctr"], 1, MAX_CTR)
    _limit(len(canonical(frame)), MAX_BOX)
    ct = unb64(frame["ct"])
    _require(len(ct) > 16)
    _limit(len(ct), MAX_PLAIN + 16)
    return ct


def validate(frame: Obj, phase: str) -> None:
    if phase == "box":
        box_ciphertext(frame)
        return
    _require(phase in ("hello", "auth"))
    _limit(len(canonical(frame)), 2048)
    if phase == "hello":
        _fields(frame, "v type role src dst challenge eph")
        _match(_HEX, frame["src"])
        _match(_HEX, frame["dst"])
        _require(frame["src"] != frame["dst"])
        unb64(frame["challenge"], 32)
        unb64(frame["eph"], 32)
    else:
        _fields(frame, "v type role sid sig")
        _match(_HEX, frame["sid"])
        unb64(frame["sig"], 64)
    _integer(frame["v"], 1, 1)
    _require(frame["type"] == phase)
    _require(frame["role"] in ("client", "server"))


def validate_body(body: Obj) -> None:
    """Verinin türe özgü denetimi makbuz aramasından sonra yapılır."""
    _fields(body, "v stream src dst type id seq ts data")
    _integer(body["v"], 1, 1)
    for key in ("stream", "src", "dst"):
        _match(_HEX, body[key])
    _require(body["src"] != body["dst"])
    _match(_ID, body["id"])
    _integer(body["ts"])
    _require(type(body["type"]) is str and type(body["data"]) is dict)
    if body["type"] in CONTROL:
        _integer(body["seq"], 0, 0)
    else:
        _require(body["type"] in PERSISTENT)
        _integer(body["seq"], 1)


def reference(body: Obj) -> Obj:
    validate_body(body)
    _require(body["seq"] > 0)
    return {"id": body["id"], "seq": body["seq"],
            "digest": hashlib.sha256(canonical(body)).hexdigest()}


def _argument(value):
    if type(value) is str:
        _text(value, 1, 256, visible=True)
        _require(value.isprintable() and not value.startswith("-"))
        _require("/" not in value and "\\" not in value)
    elif type(value) is not bool:
        _integer(value, 0, 2147483647)


def _schema(schema):
    _fields(schema, "type properties required additionalProperties")
    _require(schema["type"] == "object" and schema["additionalProperties"] is False)
    props, required = schema["properties"], schema["required"]
    _require(type(props) is dict and len(props) <= 16)
    _require(type(required) is list and len(required) == len(props))
    _require(all(type(k) is str for k in required) and set(required) == props.keys())
    for name, spec in props.items():
        _match(_PARAM, name)
        _require(type(spec) is dict)
        if spec.get("type") == "string":
            _fields(spec, "type enum")
            values = spec["enum"]
            _require(type(values) is list and 1 <= len(values) <= 32)
            for value in values:
                _require(type(value) is str)
                _argument(value)
            _require(len(set(values)) == len(values))
        elif spec.get("type") == "integer":
            _fields(spec, "type minimum maximum")
            _integer(spec["minimum"], 0, 2147483647)
            _integer(spec["maximum"], spec["minimum"], 2147483647)
        else:
            _fields(spec, "type")
            _require(spec["type"] == "boolean")


def _tools(tools):
    _require(type(tools) is list and len(tools) <= 32)
    last = ""
    for tool in tools:
        _fields(tool, "name description schema otomatik_izinli")
        _match(_NAME, tool["name"])
        _require(tool["name"] > last)
        last = tool["name"]
        _text(tool["description"], 1, 512, line=True)
        _require(type(tool["otomatik_izinli"]) is bool)
        _schema(tool["schema"])


def _result(data):
    _match(_ID, data["call_id"])
    status, code = data["status"], data["exit"]
    _require(status in ("ok", "failed", "denied", "timeout", "interrupted", "invalid"))
    if code is not None:
        _integer(code, 1 - signal.NSIG, 255)
    _require(status != "ok" or code == 0)
    _integer(data["ms"])
    _require(type(data["cut"]) is bool)
    out, err = data["stdout"], data["stderr"]
    _require(type(out) is str and type(err) is str)
    _limit(len(out.encode()) + len(err.encode()), 32768)
    if status in ("denied", "invalid"):
        _require(code is None and data["ms"] == 0 and not out and not err and not data["cut"])


def _offer(data):
    name = data["name"]
    _text(name, 1, 255, line=True)
    _require(name not in (".", "..") and "/" not in name and "\\" not in name)
    _require(all(unicodedata.category(c) not in ("Cc", "Cf") for c in name))
    _integer(data["size"])
    _match(_HEX, data["sha256"])
    chunk = data["chunk"]
    _integer(chunk, 65536, MAX_CHUNK)
    _require(chunk & (chunk - 1) == 0)
    _require(data["kind"] in ("file", "code"))
    _text(data["mime"], 1, 127)
    _match(_MIME, data["mime"])


def _chunk(data):
    _match(_ID, data["file_id"])
    _integer(data["offset"])
    _match(_HEX, data["sha256"])
    _require(type(data["bytes"]) is str)
    _limit(len(data["bytes"]), (4 * MAX_CHUNK + 2) // 3)
    raw = unb64(data["bytes"])
    _limit(len(raw), MAX_CHUNK)
    _require(raw)
    if hashlib.sha256(raw).hexdigest() != data["sha256"]:
        raise Fault(HASH_MISMATCH)


def _control(kind, data):
    if kind == "error":
        _require(type(data["code"]) is str and data["code"] in ERROR_CODES)
        return
    ref = data["ref"]
    _fields(ref, "id seq digest")
    _match(_ID, ref["id"])
    _match(_HEX, ref["digest"])
    seq = ref["seq"]
    _integer(seq, 1)
    if kind == "file.ack":
        _match(_ID, data["file_id"])
        _integer(data["next"])
        _require(type(data["complete"]) is bool)
        if ref["id"] == data["file_id"]:
            _require(data["next"] == 0 and not data["complete"])
    elif kind == "nack":
        code, expected = data["code"], data["expected"]
        _require(type(code) is str and code in TEMPORARY | PERMANENT)
        _integer(expected, 1)
        if code == GAP:
            _require(expected < seq)
        else:
            _require(expected == seq + int(code in PERMANENT))


_DATA_FIELDS = {
    "msg": "thread subject text reply_to",
    "relay.msg": "reply_to text",
    "tool.list": "rev tools",
    "tool.call": "name rev args thread",
    "tool.result": "call_id status stdout stderr exit ms cut",
    "file.offer": "name size sha256 chunk kind mime thread",
    "file.chunk": "file_id offset bytes sha256",
    "file.done": "file_id size sha256",
    "ack": "ref",
    "file.ack": "ref file_id next complete",
    "nack": "ref code expected",
    "error": "code",
}


def validate_data(kind: str, data: Obj) -> None:
    _require(type(kind) is str and kind in _DATA_FIELDS)
    _fields(data, _DATA_FIELDS[kind])
    size = len(canonical(data))
    if kind != "file.chunk":
        _limit(size, 262144)
    if kind == "msg" or data.get("thread") is not None:
        _match(_ID, data["thread"])
    if kind in ("msg", "relay.msg"):
        if kind == "msg":
            _text(data["subject"], 1, 256, line=True, visible=True)
        _text(data["text"], 1, 65536, visible=True)
        if kind == "relay.msg" or data["reply_to"] is not None:
            _match(_ID, data["reply_to"])
    elif kind == "tool.list":
        _match(_HEX, data["rev"])
        _tools(data["tools"])
    elif kind == "tool.call":
        _match(_NAME, data["name"])
        _match(_HEX, data["rev"])
        args = data["args"]
        _require(type(args) is dict)
        _limit(len(canonical(args)), 16384)
        _require(len(args) <= 16)
        for name, value in args.items():
            _match(_PARAM, name)
            _argument(value)
    elif kind == "tool.result":
        _result(data)
    elif kind == "file.offer":
        _offer(data)
    elif kind == "file.chunk":
        _chunk(data)
    elif kind == "file.done":
        _match(_ID, data["file_id"])
        _integer(data["size"])
        _match(_HEX, data["sha256"])
    else:
        _control(kind, data)
