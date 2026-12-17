import asyncio
import hashlib
import unittest
from dataclasses import FrozenInstanceError, fields
from unittest.mock import AsyncMock, Mock

from kovan.cerceve import read_frame, write_frame
from kovan.protokol import (
    MAX_INT, b64, canonical, decode, reference, unb64, validate, validate_body, validate_data,
)
from kovan.sozlesme import Context, Fault, Peer, TOO_LARGE
from tests.destek import (
    BAD_WIRE, DATA, GOOD_WIRE, HEX, ID, OTHER_ID, REF, SCHEMA, TOOL, FakeClock, body, temp_root,
)


class ContractTest(unittest.TestCase):
    def test_context(self):
        self.assertEqual([f.name for f in fields(Context)],
                         "mode root clock cfg me peer store delivery stop wake".split())
        peer = Peer(10, 20, 30)
        with self.assertRaises(FrozenInstanceError):
            peer.uid = 0
        error = Fault("storage", "db", True)
        self.assertEqual((str(error), error.code, error.field, error.retryable),
                         ("storage", "storage", "db", True))

    def test_helpers(self):
        clock = FakeClock(1000)
        clock.advance(1.25)
        self.assertEqual((clock.wall_ms(), clock.monotonic()), (2250, 1.25))
        with temp_root() as root:
            self.assertTrue((root / "var/lib/kovan/keys").is_dir())
        self.assertFalse(root.exists())


class JsonTest(unittest.TestCase):
    def test_canonical(self):
        value = {"z": [None, True, False, -MAX_INT], "_": "ç/😀", "A": '"\\\b\t\n\f\r\x00\x1f'}
        expected = (r'{"A":"\"\\\b\t\n\f\r\u0000\u001f","_":"ç/😀","z":[null,true,false,-9007199254740991]}')
        self.assertEqual(canonical(value), expected.encode())
        self.assertEqual(decode(expected.encode(), 256), value)
        self.assertNotEqual(canonical("é"), canonical("e\u0301"))

    def test_strict(self):
        for raw in (b'{ "z":1, "a":0 }', b'{"z":1,"a":0}', b'{"a":-0,"z":1}\n',
                    br'{"a":0,"\u007a":1}'):
            self.assertEqual(canonical(decode(raw, 100, strict=False)), b'{"a":0,"z":1}')
            with self.assertRaises(Fault):
                decode(raw, 100)
        with self.assertRaises(Fault):
            decode(b'{}', 1)
        self.assertEqual(decode(b'{}', 2), {})

    def test_rejected(self):
        for bad in (1.0, float("nan"), float("inf"), 2**53, -(2**53), "\ud800",
                    {1: True}, {"a" * 65: 0}, {"1": 0}, {"ç": 0}, (1,), b""):
            with self.subTest(value=bad), self.assertRaises(Fault):
                canonical(bad)
        for raw in (b'[]', b'\xef\xbb\xbf{}', b'{"a":"\xff"}', br'{"a":"\ud800"}',
                    br'{"a":{"k":1,"\u006b":2}}', b'{"a":NaN}', b'{"a":Infinity}',
                    b'{"a":-Infinity}', b'{"a":1.0}', b'{"a":1e2}', b'{"a":-9007199254740992}',
                    b'{"a":' + b'9' * 5000 + b'}', b'{"a":' + b'[' * 5000 + b']' * 5000 + b'}'):
            with self.subTest(raw=raw[:32]), self.assertRaises(Fault):
                decode(raw, 20000, strict=False)

    def test_depth_nodes(self):
        obj = 0
        for _ in range(16):
            obj = {"k": obj}
        self.assertEqual(decode(canonical(obj), 256), obj)
        with self.assertRaises(Fault):
            canonical([obj])
        canonical([0] * 16383)
        with self.assertRaises(Fault):
            canonical([0] * 16384)

    def test_base64(self):
        self.assertEqual(b64(b'\xfb\xff'), "-_8")
        self.assertEqual(unb64("-_8", 2), b'\xfb\xff')
        for text in ("A", "-_8=", "+/8", "-_9", "-_8\n", "ğ"):
            with self.assertRaises(Fault):
                unb64(text)


class WireTest(unittest.TestCase):
    def test_outer(self):
        for phase, raw in GOOD_WIRE.items():
            with self.subTest(phase=phase):
                frame = decode(raw, 2048)
                validate(frame, phase)
                for bad in (decode(BAD_WIRE[phase], 2048), dict(frame, v=True),
                            dict(frame, v=2), dict(frame, extra=0), dict(frame, type="other"),
                            *(dict(frame, **{key: None}) for key in frame)):
                    with self.assertRaises(Fault):
                        validate(bad, phase)
                with self.assertRaises(Fault):
                    validate(frame, "auth" if phase != "auth" else "hello")

    def test_outer_bounds(self):
        frame = decode(GOOD_WIRE["box"], 2048)
        validate(dict(frame, ctr=2**24), "box")
        for patch in ({"ctr": True}, {"ctr": 2**24 + 1}, {"ct": "AA"}, {"ct": "A" * 2097152}):
            with self.assertRaises(Fault):
                validate({**frame, **patch}, "box")
        hello = decode(GOOD_WIRE["hello"], 2048)
        for patch in ({"challenge": "A" * 42}, {"eph": "A" * 44}, {"src": "A" * 64}):
            with self.assertRaises(Fault):
                validate({**hello, **patch}, "hello")

    def test_body(self):
        for patch in ({"v": True}, {"extra": 0}, {"stream": "A" * 64}, {"src": HEX[:63]},
                      {"dst": body()["src"]}, {"type": "job"}, {"type": []}, {"data": []},
                      {"id": ID.replace("-4", "-1")}, {"id": ID.replace("-8", "-7")},
                      {"id": ID[:-1] + "F"}, {"seq": 0}, {"seq": True}, {"ts": -1},
                      {"ts": False}, {"seq": MAX_INT + 1}):
            with self.subTest(patch=patch), self.assertRaises(Fault):
                validate_body({**body(), **patch})
        validate_body(body(seq=MAX_INT, ts=MAX_INT))
        for kind in ("ack", "file.ack", "nack", "error"):
            with self.assertRaises(Fault):
                validate_body(body(kind, seq=1))
        validate_body(body(data={"bad": 1}))

    def test_reference(self):
        self.assertEqual(reference(body()), {"id": ID, "seq": 1,
                         "digest": hashlib.sha256(canonical(body())).hexdigest()})
        with self.assertRaises(Fault):
            reference(body("ack"))

    def test_all_closed(self):
        for kind, data in DATA.items():
            with self.subTest(kind=kind):
                validate_body(decode(canonical(body(kind)), 4096))
                validate_data(kind, data)
                with self.assertRaises(Fault):
                    validate_data(kind, dict(data, extra=0))
                for key in data:
                    partial = data.copy()
                    del partial[key]
                    with self.assertRaises(Fault):
                        validate_data(kind, partial)
                    with self.assertRaises(Fault):
                        validate_data(kind, {**data, key: [] if key != "tools" else {}})
        with self.assertRaises(Fault):
            validate_data("unknown", {})

    def reject(self, kind, *changes):
        for patch in changes:
            with self.subTest(kind=kind, fields=list(patch)), self.assertRaises(Fault):
                validate_data(kind, {**DATA[kind], **patch})

    def test_message(self):
        validate_data("msg", dict(DATA["msg"], subject="a", text="ç"))
        validate_data("msg", dict(DATA["msg"], subject="ş" * 128, text="😀" * 16384, reply_to=ID))
        self.reject("msg", {"thread": None}, {"subject": "a\nb"}, {"subject": "a\u2028b"},
                    {"subject": "ş" * 129}, {"text": "ç" * 32769}, {"text": " \u200b\t"},
                    {"subject": ""}, {"reply_to": "bad"}, {"text": "a" + "\0" * 50000})

    def test_relay(self):
        validate_data("relay.msg", dict(reply_to=ID, text="ş" * 32768))
        self.reject("relay.msg", {"reply_to": None}, {"reply_to": 1}, {"reply_to": "bad"},
                    {"text": ""}, {"text": " \u200b\t"}, {"text": "ş" * 32769},
                    {"text": "a" + "\0" * 50000}, {"thread": ID})

    def test_catalog(self):
        tools = [dict(TOOL, name=f"a{i:02}", description="ş" * 256) for i in range(32)]
        for value in ([], tools):
            validate_data("tool.list", dict(DATA["tool.list"], tools=value))
        self.reject("tool.list", {"tools": tools + [TOOL]}, {"tools": tools[::-1]},
                    {"tools": [TOOL, TOOL]}, {"rev": HEX[:-1]})
        for patch in ({"name": "A"}, {"name": "a" * 49}, {"description": "x\n"},
                      {"otomatik_izinli": 1}, {"argv": []}, {"description": "a" * 513}):
            self.reject("tool.list", {"tools": [{**TOOL, **patch}]})

    def test_schema(self):
        props = {"x": {"type": "integer", "minimum": 0, "maximum": 2147483647},
                 "s": {"type": "string", "enum": ["a", "b"]}, "b": {"type": "boolean"}}
        schema = dict(SCHEMA, properties=props, required=list(props))
        validate_data("tool.list", dict(DATA["tool.list"], tools=[dict(TOOL, schema=schema)]))
        for patch in ({"required": ["x", "s", "s"]}, {"required": []}, {"additionalProperties": 0},
                      {"description": "abc"}, {"required": [{}]}):
            self.reject("tool.list", {"tools": [dict(TOOL, schema={**schema, **patch})]})
        for spec in ({"type": "string"}, {"type": "object"}, {"type": "boolean", "enum": []},
                     dict(props["x"], minimum=True), dict(props["x"], maximum=-1),
                     *(dict(props["s"], enum=v) for v in ([], ["a", "a"], ["-a"], ["/"], [1]))):
            bad = dict(schema, properties=dict(props, x=spec))
            self.reject("tool.list", {"tools": [dict(TOOL, schema=bad)]})

    def test_call(self):
        args = {f"x{i}": "a" * 256 for i in range(16)}
        validate_data("tool.call", dict(DATA["tool.call"], args=args, thread=ID, name="a" * 48))
        self.reject("tool.call", {"name": "-"}, {"args": {"a": -1}}, {"args": {"a": {}}},
                    {"args": {"A": True}}, {"args": dict(args, more=1)}, {"thread": "x"},
                    {"args": {"x": "a" * 16384}}, {"rev": "bad"})

    def test_result(self):
        d = DATA["tool.result"]
        for status, code in (("ok", 0), ("failed", -9), ("failed", 255), ("denied", None),
                             ("invalid", None), ("timeout", -15), ("interrupted", None)):
            validate_data("tool.result", dict(d, status=status, exit=code))
        validate_data("tool.result", dict(d, stderr="ş" * 16384, cut=True, ms=MAX_INT))
        self.reject("tool.result", {"status": "error"}, {"exit": False}, {"exit": None},
                    {"exit": 1}, {"status": "failed", "exit": 256}, {"ms": -1}, {"cut": 0},
                    {"stdout": "a" * 32768, "stderr": "b"}, {"status": "denied", "exit": 0})

    def test_files(self):
        for size in (0, MAX_INT):
            validate_data("file.offer", dict(DATA["file.offer"], name="a" * 255, size=size,
                                              mime="a/" + "b" * 125, chunk=2**20))
            validate_data("file.done", dict(DATA["file.done"], size=size))
        self.reject("file.offer", *({"name": n} for n in
                    ("", ".", "..", "a/b", "a\\b", "a\0", "x\x7f", "a" * 256)),
                    {"kind": "dir"}, {"size": False}, {"chunk": 65535}, {"chunk": 65537},
                    {"chunk": 2**21}, {"mime": "x/y;z"}, {"mime": "x/ğ"}, {"mime": "a"})
        raw = bytes(2**20)
        validate_data("file.chunk", dict(DATA["file.chunk"], bytes=b64(raw),
                                          sha256=hashlib.sha256(raw).hexdigest()))
        self.reject("file.chunk", {"bytes": ""}, {"bytes": "YR"}, {"offset": -1},
                    {"sha256": HEX}, {"bytes": b64(raw + b"a")})
        self.reject("file.done", {"size": -1}, {"file_id": "x"}, {"sha256": HEX[1:]})

    def test_control(self):
        for kind in ("ack", "file.ack", "nack"):
            self.reject(kind, {"ref": dict(REF, extra=0)}, {"ref": dict(REF, seq=0)},
                        {"ref": dict(REF, digest="x")}, {"ref": dict(REF, id=HEX)})
        validate_data("file.ack", dict(DATA["file.ack"], file_id=OTHER_ID, next=MAX_INT, complete=True))
        self.reject("file.ack", {"next": -1}, {"complete": 1}, {"next": 1})
        for code in ("conflict", "desync", "internal"):
            validate_data("error", {"code": code})
        self.reject("error", {"code": "busy"})
        for code in ("busy", "storage", "gap", "schema", "policy", "too_large", "unknown_ref",
                     "stale_catalog", "hash_mismatch", "bad_offset"):
            n = {"busy": 2, "storage": 2, "gap": 1}.get(code, 3)
            validate_data("nack", {"ref": dict(REF, seq=2), "code": code, "expected": n})
        self.reject("nack", {"expected": 1}, {"code": "busy"}, {"code": "gap"}, {"code": "internal"})


class FrameTest(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip_limit(self):
        writer = Mock(drain=AsyncMock())
        obj = {"k": "ş" * (2**20 - 4)}
        await write_frame(writer, obj)
        writer.drain.assert_awaited_once()
        raw = writer.write.call_args.args[0]
        self.assertEqual(raw, b"\x00\x20\x00\x00" + canonical(obj))
        reader = asyncio.StreamReader()
        reader.feed_data(raw + b"\0\0\0\2{}")
        self.assertEqual(await read_frame(reader), obj)
        self.assertEqual(await read_frame(reader), {})

    async def test_oversize_before_io(self):
        writer = Mock()
        with self.assertRaises(Fault) as err:
            await write_frame(writer, {"k": "x" * (2**21 - 7)})
        self.assertEqual(err.exception.code, TOO_LARGE)
        writer.write.assert_not_called()
        reader = Mock(readexactly=AsyncMock(return_value=(2**21 + 1).to_bytes(4, "big")))
        with self.assertRaises(Fault) as err:
            await read_frame(reader)
        self.assertEqual(err.exception.code, TOO_LARGE)
        reader.readexactly.assert_awaited_once_with(4)

    async def test_malformed(self):
        for raw in (b"", b"\0" * 4, b"\0\0\0\2{", b"\0\0\0\3{ }", b"\0\0\0\2[]"):
            reader = asyncio.StreamReader()
            reader.feed_data(raw)
            reader.feed_eof()
            with self.assertRaises(Fault):
                await read_frame(reader)
        with self.assertRaises(Fault):
            await write_frame(Mock(), [])
