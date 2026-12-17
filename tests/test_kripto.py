import hashlib
import unittest
from dataclasses import replace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from kovan.kripto import (
    begin, generate, identity_bytes, identity_from_bytes, identity_from_seeds,
    open_box, pin, public, seal, sign, stream_id,
)
from kovan.protokol import b64, canonical, decode, unb64, validate_data
from kovan.sozlesme import AUTH, CLOSED, TIMEOUT, Fault, Record
from tests.destek import HEX, body, identities


def remote(me):
    doc = public(me)
    return pin(doc, doc["ed_fp"], doc["x_fp"])


def wire(value):
    return decode(canonical(value), 2**21)


class KeysTest(unittest.TestCase):
    def test_identity_file(self):
        a, _ = identities()
        doc = {"v": 1, "ed_seed": b64(b"A" * 32), "x_secret": b64(b"a" * 32)}
        self.assertEqual(identity_bytes(a), canonical(doc))
        self.assertEqual(public(identity_from_bytes(identity_bytes(a))), public(a))
        for change in ({"v": True}, {"v": 2}, {"ed_seed": "AA"}, {"x_secret": ""},
                       {"extra": 0}, {"x_secret": doc["x_secret"] + "="}):
            with self.assertRaises(Fault):
                identity_from_bytes(canonical({**doc, **change}))

    def test_generation(self):
        a, b = generate(), generate()
        self.assertNotEqual(a.kid, b.kid)
        ed = a.ed.private_bytes_raw()
        x = a.x.private_bytes_raw()
        self.assertNotEqual(ed, x)
        self.assertEqual(public(identity_from_seeds(ed, x)), public(a))
        self.assertNotIn(b64(ed), repr(a))
        self.assertNotIn(b64(x), repr(a))
        with self.assertRaises(Fault):
            identity_from_seeds(ed[:31], x)

    def test_fingerprints(self):
        a, _ = identities()
        ed = a.ed.public_key().public_bytes_raw()
        x = a.x.public_key().public_bytes_raw()
        self.assertEqual(public(a), {
            "v": 1, "ed_public": b64(ed), "x_public": b64(x),
            "ed_fp": "ed25519:sha256:" + hashlib.sha256(ed).hexdigest(),
            "x_fp": "x25519:sha256:" + hashlib.sha256(x).hexdigest(),
            "kid": hashlib.sha256(b"kovan/v1/kid\0" + ed + x).hexdigest(),
        })
        self.assertEqual(a.kid, body()["dst"])
        peer = remote(a)
        self.assertEqual((peer.ed_public, peer.x_public, peer.kid), (ed, x, a.kid))

    def test_pin(self):
        doc = public(generate())
        ed, x = doc["ed_fp"], doc["x_fp"]
        for ef, xf in ((ed, x[:-1]), (ed.upper(), x), (x, ed)):
            with self.assertRaises(Fault):
                pin(doc, ef, xf)
        for changes in ({"v": True}, {"v": 2}, {"unknown": 1}, {"kid": HEX},
                        {"ed_public": "AA"}, {"x_public": "AA"},
                        {"ed_fp": ed[:-1]}, {"x_fp": x[:-1]}):
            with self.assertRaises(Fault):
                pin({**doc, **changes}, ed, x)
        # Yeniden hesaplanmış parmak izi ve kid de sıfır DH sonucunu meşru kılmaz.
        zero = bytes(32)
        zfp = "x25519:sha256:" + hashlib.sha256(zero).hexdigest()
        kid = hashlib.sha256(b"kovan/v1/kid\0" + unb64(doc["ed_public"]) + zero).hexdigest()
        with self.assertRaises(Fault):
            pin(dict(doc, x_public=b64(zero), x_fp=zfp, kid=kid), ed, zfp)

    def test_shared_component(self):
        a, _ = identities()
        for peer in (a, identity_from_seeds(b"A" * 32, b"b" * 32),
                     identity_from_seeds(b"B" * 32, b"a" * 32)):
            with self.assertRaises(Fault):
                begin(a, remote(peer), "server")


class PairTest(unittest.TestCase):
    def setUp(self):
        self.a, self.b = identities()
        self.server, self.client = remote(self.a), remote(self.b)

    def start(self):
        c = begin(self.b, self.server, "client")
        s = begin(self.a, self.client, "server")
        s.accept_hello(wire(c.hello()))
        c.accept_hello(wire(s.hello()))
        return c, s

    def sessions(self):
        c, s = self.start()
        s.verify_auth(wire(c.auth()))
        auth = wire(s.auth())
        server = s.finish()
        c.verify_auth(auth)
        return c.finish(), server


class HandshakeTest(PairTest):
    def test_vectors(self):
        # Bağımsız HKDF hesabı (HMAC extract ve tek expand bloğu).
        keys = [X25519PrivateKey.from_private_bytes(x * 32) for x in (b"Y", b"X")]
        with patch("kovan.kripto.X25519PrivateKey.generate", side_effect=keys), \
             patch("kovan.kripto.secrets.token_bytes", side_effect=[b"1" * 32, b"2" * 32]):
            c, s = self.sessions()
        self.assertEqual(s.sid, "f82eeab26c6ca3623c799f563135947ba82e4260d66cd2f415d57727ad08622b")
        self.assertEqual(s.tx_key.hex(), "f3d42ae0e61170e521af7b0d8a5935037a6fc086e89e1745f4b25a244dd83fc3")
        self.assertEqual(c.tx_key.hex(), "2836d716013f5a2011bef8dc91b387bce2a67f4ed141c3d9eff7d19a397bc2a5")
        self.assertEqual(c.stream, body()["stream"])
        self.assertEqual(s.stream, stream_id(self.a.kid, self.b.kid))
        self.assertEqual((c.tx_key, c.rx_key, c.sid), (s.rx_key, s.tx_key, s.sid))

    def test_fresh(self):
        c, s = self.sessions()
        other, _ = self.sessions()
        self.assertNotEqual(c.sid, other.sid)
        self.assertNotEqual(c.tx_key, other.tx_key)
        self.assertNotEqual(c.tx_key, s.tx_key)
        self.assertEqual(c.stream, other.stream)

    def test_order(self):
        with self.assertRaises(Fault):
            begin(self.a, self.client, "peer")
        with self.assertRaises(Fault):
            begin(self.a, self.client, "server").hello()
        c, s = self.start()
        with self.assertRaises(Fault):
            s.auth()
        with self.assertRaises(Fault):
            s.verify_auth(c.auth())
        c, s = self.start()
        with self.assertRaises(Fault):
            c.finish()
        c, s = self.start()
        s.verify_auth(c.auth())
        c.verify_auth(s.auth())
        c.finish()
        with self.assertRaises(Fault):
            c.finish()

    def test_hello(self):
        for change in ({"role": "server"}, {"src": HEX}, {"dst": HEX}, {"v": 0},
                       {"eph": b64(bytes(32))}, {"eph": b64(b"\1" + bytes(31))}):
            c = begin(self.b, self.server, "client")
            s = begin(self.a, self.client, "server")
            with self.subTest(change=change), self.assertRaises(Fault):
                s.accept_hello({**c.hello(), **change})

    def test_bad_auth(self):
        for change in ({"role": "server"}, {"sig": b64(bytes(64))}, {"sid": HEX}):
            c, s = self.start()
            with self.assertRaises(Fault):
                s.verify_auth({**c.auth(), **change})
            with self.assertRaises(Fault):
                s.auth()
        c, s = self.start()
        s.verify_auth(c.auth())
        with self.assertRaises(Fault):
            c.verify_auth(dict(s.auth(), sig=b64(bytes(64))))
        with self.assertRaises(Fault):
            c.finish()

    def test_replay_and_role_binding(self):
        c, _ = self.start()
        old = c.auth()
        for role in ("client", "server"):
            c, s = self.start()
            auth = c.auth()
            if role == "client":
                sig = old["sig"]
            else:
                sig = b64(self.b.ed.sign(b"kovan/v1/auth/server\0" + bytes.fromhex(auth["sid"])))
            with self.assertRaises(Fault):
                s.verify_auth(dict(auth, sig=sig))

    def test_deadline(self):
        with patch("kovan.kripto.time.monotonic", return_value=0.0) as now:
            c, s = self.start()
            now.return_value = 9.9
            s.verify_auth(c.auth())
            now.return_value = 10.01
            with self.assertRaises(Fault) as exc:
                s.auth()
            self.assertEqual(exc.exception.code, TIMEOUT)


class BoxTest(PairTest):
    def test_both_directions(self):
        c, s = self.sessions()
        for count, kind in enumerate(("msg", "ack", "file.chunk", "error"), 1):
            forward = sign(self.b, body(kind))
            reverse = sign(self.a, body(kind, src=self.a.kid, dst=self.b.kid))
            a, b = wire(seal(c, forward)), wire(seal(s, reverse))
            self.assertEqual((a["ctr"], b["ctr"]), (count, count))
            self.assertEqual(open_box(s, self.client, a), forward)
            self.assertEqual(open_box(c, self.server, b), reverse)

    def test_offline_reseal(self):
        original = body()
        signed = sign(self.b, original)
        original["data"]["text"] = "changed"
        self.assertEqual(signed.body, body())
        self.b.ed.public_key().verify(unb64(signed.sig), b"kovan/v1/record\0" + canonical(body()))
        c, _ = self.sessions()
        first = seal(c, signed)
        c, s = self.sessions()
        second = seal(c, signed)
        self.assertNotEqual(first["ct"], second["ct"])
        self.assertEqual(open_box(s, self.client, second), signed)

    def test_replay_and_gap(self):
        c, s = self.sessions()
        record = sign(self.b, body())
        first = seal(c, record)
        open_box(s, self.client, first)
        with self.assertRaises(Fault):
            open_box(s, self.client, first)
        with self.assertRaises(Fault):
            open_box(s, self.client, seal(c, record))
        c, s = self.sessions()
        seal(c, record)
        with self.assertRaises(Fault):
            open_box(s, self.client, seal(c, record))

    def test_header_and_tag(self):
        for target in ("sid", "ctr", "ct", "tag", "peer"):
            c, s = self.sessions()
            box = seal(c, sign(self.b, body()))
            if target in ("ct", "tag"):
                raw = bytearray(unb64(box["ct"]))
                raw[0 if target == "ct" else -1] ^= 1
                box["ct"] = b64(raw)
            elif target == "sid":
                box["sid"] = HEX
            elif target == "ctr":
                box["ctr"] += 1
            peer = self.server if target == "peer" else self.client
            with self.subTest(target=target), self.assertRaises(Fault):
                open_box(s, peer, box)
            self.assertTrue(s.closed)
            self.assertEqual(s.rx_ctr, 0)

    def test_signature_inside_valid_aead(self):
        c, s = self.sessions()
        bad = Record(body(), b64(bytes(64)))
        box = seal(c, bad)
        with self.assertRaises(Fault) as exc:
            open_box(s, self.client, box)
        self.assertEqual(exc.exception.code, AUTH)

    def test_plain_and_direction(self):
        for target in ("whitespace", "dst", "src", "stream", "extra", "v", "control"):
            c, s = self.sessions()
            value = body("ack", data={}) if target == "control" else body()
            if target in ("dst", "src", "stream"):
                value[target] = HEX
            if target == "v":
                value["v"] = 2
            sig = self.b.ed.sign(b"kovan/v1/record\0" + canonical(value))
            signed = {"body": value, "sig": b64(sig)}
            if target == "extra":
                signed["extra"] = 1
            plain = canonical(signed) + (b" " if target == "whitespace" else b"")
            header = {"v": 1, "type": "box", "sid": s.sid, "ctr": 1}
            ct = ChaCha20Poly1305(c.tx_key).encrypt(bytes(11) + b"\1", plain,
                                                  b"kovan/v1/box\0" + canonical(header))
            with self.subTest(target=target), self.assertRaises(Fault):
                open_box(s, self.client, dict(header, ct=b64(ct)))

    def test_permanent_rejection_after_open(self):
        c, s = self.sessions()
        bad = sign(self.b, body("tool.call", data={}))
        record = open_box(s, self.client, seal(c, bad))
        with self.assertRaises(Fault):
            validate_data(record.body["type"], record.body["data"])
        self.assertFalse(s.closed)

    def test_max_chunk(self):
        raw = b"x" * 1048576
        value = body("file.chunk")
        value["data"].update(bytes=b64(raw), sha256=hashlib.sha256(raw).hexdigest())
        c, s = self.sessions()
        signed = sign(self.b, value)
        self.assertEqual(open_box(s, self.client, wire(seal(c, signed))), signed)

    def test_limits_and_failure(self):
        c, s = self.sessions()
        signed = sign(self.b, body())
        c.tx_ctr = s.rx_ctr = 2**24 - 1
        self.assertEqual(open_box(s, self.client, seal(c, signed)), signed)
        with self.assertRaises(Fault) as exc:
            seal(c, signed)
        self.assertEqual(exc.exception.code, CLOSED)
        self.assertTrue(c.closed)
        with self.assertRaises(Fault):
            seal(s, sign(self.a, body(src=self.a.kid, dst=self.b.kid)))
        c, _ = self.sessions()
        c.started -= 86400
        with self.assertRaises(Fault) as exc:
            seal(c, signed)
        self.assertEqual(exc.exception.code, TIMEOUT)
        self.assertTrue(c.closed)
        c, _ = self.sessions()
        with self.assertRaises(Fault):
            seal(c, replace(signed, sig=""))
        self.assertEqual(c.tx_ctr, 1)
        with self.assertRaises(Fault):
            seal(c, signed)

    def test_encryption_failure(self):
        c, _ = self.sessions()
        signed = sign(self.b, body())
        with patch("kovan.kripto.ChaCha20Poly1305") as cipher:
            cipher.return_value.encrypt.side_effect = ValueError("test")
            with self.assertRaises(Fault) as exc:
                seal(c, signed)
            self.assertEqual(str(exc.exception), "internal")
        self.assertTrue(c.closed)
        self.assertEqual(c.tx_ctr, 1)
        with self.assertRaises(Fault):
            seal(c, signed)

    def test_plain_limit(self):
        with self.assertRaises(Fault):
            sign(self.b, body(data={"text": "x" * 1572864}))
        # İmzalı nesne, body, sekiz skaler alan, data, dizi ve sig toplam 13 düğüm.
        values = [0] * (16384 - 13)
        sign(self.b, body(data={"args": values}))
        values.append(0)
        with self.assertRaises(Fault):
            sign(self.b, body(data={"args": values}))
