import asyncio
import re
import ssl
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from unittest.mock import patch
from uuid import uuid4

import websockets
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from websockets.asyncio import client, server
from websockets.exceptions import InvalidStatus
from websockets.frames import OP_PONG

from kovan import kripto, tasima
from kovan.protokol import MAX_BOX, canonical, decode, reference
from kovan.sozlesme import Config, Context, Fault
from tests.destek import BAD_WIRE, ID, OTHER_ID, FakeClock, body, identities, temp_root


def loopback(url):
    if not re.fullmatch(r"ws://127\.0\.0\.1:[0-9]+/ws", url):
        raise Fault("policy")
    return tasima._Direct(url, proxy=None, **tasima._OPTIONS,
                          create_connection=tasima._connection(client.ClientConnection))


def remote(identity):
    doc = kripto.public(identity)
    return kripto.pin(doc, doc["ed_fp"], doc["x_fp"])


class Delivery:
    def __init__(self, me, peer):
        self.me, self.peer = me, peer
        self.out, self.incoming, self.receipts = [], [], []
        self.attempts = 0
        self.confirmed = asyncio.Event()
        self.on_receive = None

    def enqueue(self, tx, kind, id, data):
        record = kripto.sign(self.me, body(kind, src=self.me.kid, dst=self.peer.kid,
                                           id=id, seq=len(self.out) + 1, data=data))
        self.out.append(record)
        return record

    def message(self, id=ID):
        return self.enqueue(None, "msg", id, dict(body()["data"], thread=id))

    def next_record(self):
        if self.out:
            self.attempts += 1
            return self.out[0]
        return None

    async def receive(self, record):
        self.incoming.append(record)
        if self.on_receive:
            self.on_receive()
        return kripto.sign(self.me, body("ack", id=str(uuid4()), src=self.me.kid,
                                         dst=self.peer.kid, data={"ref": reference(record.body)}))

    def confirm(self, receipt):
        if receipt in self.receipts:
            return
        if not self.out or receipt.body["data"]["ref"] != reference(self.out[0].body):
            raise Fault("conflict")
        self.receipts.append(receipt)
        self.out.pop(0)
        self.confirmed.set()

    def recover(self):
        pass


def context(root, role):
    a, b = identities()
    me, peer = (a, b) if role == "server" else (b, a)
    cfg = Config({"dinle": {"adres": "127.0.0.1", "port": 0, "yol": "/ws"},
                  "es": {"url": "wss://127.0.0.1/ws"}}, "rev")
    return Context(role, root, FakeClock(), cfg, me, remote(peer), None, Delivery(me, peer),
                   asyncio.Event(), asyncio.Event())


async def send(ws, obj):
    await ws.send(canonical(obj).decode())


async def read(ws):
    return decode((await asyncio.wait_for(ws.recv(), 2)).encode(), MAX_BOX)


async def login(ws, ctx):
    hs = kripto.begin(ctx.me, ctx.peer, "client")
    await send(ws, hs.hello())
    hs.accept_hello(await read(ws))
    await send(ws, hs.auth())
    hs.verify_auth(await read(ws))
    return hs.finish()


class Transport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        roots = temp_root()
        root = roots.__enter__()
        self.addCleanup(roots.__exit__, None, None, None)
        self.a, self.b = context(root, "server"), context(root, "client")
        self.listener = await tasima._listen(self.a)
        self.addAsyncCleanup(self.listener.wait_closed)
        self.addCleanup(self.listener.close)
        self.url = f"ws://127.0.0.1:{self.listener.sockets[0].getsockname()[1]}/ws"

    async def closed(self, ws, code):
        await asyncio.wait_for(ws.wait_closed(), 2)
        self.assertEqual((ws.close_code, ws.close_reason), (code, ""))

    async def test_two_directions_and_stop(self):
        a, b = self.a.delivery, self.b.delivery
        first, second = a.message(), b.message(OTHER_ID)
        async with loopback(self.url) as ws:
            task = asyncio.create_task(tasima.exchange(ws, self.b, "client"))
            try:
                await asyncio.wait_for(asyncio.gather(a.confirmed.wait(), b.confirmed.wait()), 2)
                self.assertEqual((a.incoming, b.incoming), ([second], [first]))
                self.assertEqual((a.attempts, b.attempts), (1, 1))
            finally:
                self.b.stop.set()
                await asyncio.wait_for(task, 2)
            await self.closed(ws, 1001)

    async def test_wrong_peer_and_forged_auth(self):
        self.a.delivery.message()
        async with loopback(self.url) as ws:
            fake = kripto.begin(kripto.generate(), self.b.peer, "client")
            await send(ws, fake.hello())
            await self.closed(ws, 1008)
        async with loopback(self.url) as ws:
            hs = kripto.begin(self.b.me, self.b.peer, "client")
            await send(ws, hs.hello())
            hs.accept_hello(await read(ws))
            await send(ws, dict(hs.auth(), sig="A" * 86))
            await self.closed(ws, 1008)
        self.assertEqual(self.a.delivery.attempts, 0)

    async def test_deadline(self):
        self.assertEqual(tasima._HANDSHAKE, 10)
        with patch.object(tasima, "_HANDSHAKE", 0.05):
            async with loopback(self.url) as ws:
                await self.closed(ws, 1008)

    async def test_four_pending_then_one_active(self):
        candidates = []
        try:
            for _ in range(4):
                ws = await loopback(self.url)
                candidates.append(ws)
            async with loopback(self.url) as fifth:
                await self.closed(fifth, 1008)
            session = await login(candidates[0], self.b)
            async with loopback(self.url) as extra:
                await self.closed(extra, 1008)
            rec = self.a.delivery.message()
            self.a.wake.set()
            box = await read(candidates[0])
            self.assertEqual(kripto.open_box(session, self.b.peer, box), rec)
        finally:
            await asyncio.gather(*(ws.close() for ws in candidates))

    async def test_upgrade_restrictions(self):
        for path, kwargs in [("/other", {}), ("/ws?q=1", {}), ("/ws", {"origin": "bad"}),
                             ("/ws", {"subprotocols": ["v1"]}), ("/ws", {"compression": "deflate"})]:
            with self.assertRaises(InvalidStatus) as caught:
                await client.connect(self.url[:-3] + path, proxy=None,
                                     **{"compression": None, **kwargs})
            self.assertEqual(caught.exception.response.status_code, 400)

    async def test_bad_frames_and_size(self):
        for value, code in [(b"{}", 1002), (BAD_WIRE["hello"].decode(), 1002),
                            ("{} ", 1002), ("ş" * 1025, 1009), ("a" * (MAX_BOX + 1), 1009)]:
            async with loopback(self.url) as ws:
                await ws.send(value)
                await self.closed(ws, code)

    async def test_close_reason_never_echoed(self):
        async with loopback(self.url) as ws:
            await ws.close(1000, "PRIVATE")
            await self.closed(ws, 1000)

    async def test_control_priority_single_flight_and_old_ack(self):
        a, b = self.a.delivery, self.b.delivery
        async with loopback(self.url) as ws:
            session = await login(ws, self.b)
            a.on_receive = lambda: (a.message(), a.message(OTHER_ID))
            await send(ws, kripto.seal(session, b.message(str(uuid4()))))
            async def receive():
                return kripto.open_box(session, self.b.peer, await read(ws))
            ack = await receive()
            self.assertEqual(ack.body["type"], "ack")
            b.confirm(ack)
            first = await receive()
            self.assertEqual(first, a.out[0])
            self.assertEqual(a.attempts, 1)
            receipt = await b.receive(first)
            await send(ws, kripto.seal(session, receipt))
            second = await receive()
            self.assertEqual(second.body["seq"], 2)
            await send(ws, kripto.seal(session, receipt))
            # İkinci kayıt hâlâ uçuşta. Karşı yöndeki veriye ACK gönderilebilmeli.
            a.on_receive = None
            await send(ws, kripto.seal(session, b.message(str(uuid4()))))
            b.confirm(await receive())
            self.assertEqual(a.attempts, 2)
            self.assertEqual(a.out, [second])
            self.assertEqual(session.rx_ctr, 4)

    async def test_pings_and_receipt_timeout(self):
        self.assertEqual((tasima._PING, tasima._PONG, tasima._RECEIPT), (25, 15, 45))
        self.a.delivery.message()
        with patch.object(tasima, "_PING", 0.02), patch.object(tasima, "_RECEIPT", 0.2):
            async with loopback(self.url) as ws:
                pongs = []
                send_frame = ws.protocol.send_frame
                def capture(frame):
                    if frame.opcode == OP_PONG:
                        pongs.append(frame.data)
                    send_frame(frame)
                ws.protocol.send_frame = capture
                await login(ws, self.b)
                await read(ws)
                await self.closed(ws, 1001)
                self.assertGreaterEqual(len(pongs), 2)
                self.assertTrue(all(len(data) == 4 for data in pongs))
                self.assertEqual(self.a.delivery.attempts, 1)
                self.assertFalse(self.a.delivery.receipts)

    async def test_missing_pong(self):
        with patch.object(tasima, "_PING", 0.02), patch.object(tasima, "_PONG", 0.03):
            async with loopback(self.url) as ws:
                send_frame = ws.protocol.send_frame
                ws.protocol.send_frame = lambda f: None if f.opcode == OP_PONG else send_frame(f)
                await login(ws, self.b)
                await self.closed(ws, 1001)

    async def test_drop_before_receipt_and_reconnect(self):
        self.b.cfg.raw["es"]["url"] = self.url
        record = self.b.delivery.message()
        def disconnect():
            self.a.delivery.on_receive = None
            next(iter(self.listener.connections)).transport.abort()
        self.a.delivery.on_receive = disconnect
        with patch.object(tasima, "_dial", loopback), patch.object(tasima, "_BACKOFF", (0.02,)):
            task = asyncio.create_task(tasima.connect(self.b))
            try:
                await asyncio.wait_for(self.b.delivery.confirmed.wait(), 2)
            finally:
                self.b.stop.set()
                await asyncio.wait_for(task, 2)
        self.assertEqual(self.a.delivery.incoming, [record, record])
        self.assertEqual(self.b.delivery.attempts, 2)

    async def test_failed_write_discards_session(self):
        record = self.a.delivery.message()
        send_frame = tasima._send

        async def fail_box(ws, frame):
            if frame["type"] == "box":
                raise OSError("send failed")
            await send_frame(ws, frame)

        with (patch.object(tasima, "_send", fail_box),
              patch.object(kripto, "seal", wraps=kripto.seal) as seal):
            async with loopback(self.url) as ws:
                await login(ws, self.b)
                await self.closed(ws, 1001)
            seal.assert_called_once()
            old = seal.call_args.args[0]
            self.assertTrue(old.closed)
            self.assertEqual(old.tx_ctr, 1)
        async with loopback(self.url) as ws:
            session = await login(ws, self.b)
            self.assertNotEqual(session.sid, old.sid)
            box = await read(ws)
            self.assertEqual(box["ctr"], 1)
            self.assertEqual(kripto.open_box(session, self.b.peer, box), record)

    async def test_stop_drains_receive_without_ack(self):
        started, finish, committed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        receive = self.b.delivery.receive

        async def slow_commit(record):
            started.set()
            await finish.wait()
            reply = await receive(record)
            committed.set()
            return reply

        self.a.delivery.message()
        self.b.delivery.receive = slow_commit
        async with loopback(self.url) as ws:
            task = asyncio.create_task(tasima.exchange(ws, self.b, "client"))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.b.stop.set()
                await asyncio.sleep(0.02)
                self.assertFalse(task.done())
            finally:
                finish.set()
                await asyncio.wait_for(task, 2)
            self.assertTrue(committed.is_set())
            self.assertEqual(self.a.delivery.receipts, [])
            await self.closed(ws, 1001)

    async def test_storage_nack_before_close(self):
        async def unavailable(record):
            return kripto.sign(self.a.me, body(
                "nack", src=self.a.me.kid, dst=self.b.me.kid,
                data={"ref": reference(record.body), "code": "storage", "expected": 1}))
        self.a.delivery.receive = unavailable
        async with loopback(self.url) as ws:
            session = await login(ws, self.b)
            msg = self.b.delivery.message()
            await send(ws, kripto.seal(session, msg))
            reply = kripto.open_box(session, self.b.peer, await read(ws))
            self.assertEqual(reply, await unavailable(msg))
            await self.closed(ws, 1001)

    async def test_redirect_not_followed(self):
        self.assertEqual(websockets.__version__.split(".")[0], "16")
        paths = []
        def redirect(ws, request):
            paths.append(request.path)
            response = ws.respond(302, "")
            response.headers["Location"] = self.url
            return response
        async with server.serve(None, "127.0.0.1", 0, process_request=redirect) as http:
            with self.assertRaises(InvalidStatus) as caught:
                await loopback(f"ws://127.0.0.1:{http.sockets[0].getsockname()[1]}/ws")
        self.assertEqual(caught.exception.response.status_code, 302)
        self.assertEqual(paths, ["/ws"])

    async def test_plain_ws_confined_to_tests_and_bind_checked(self):
        for url in [self.url, "wss://user@127.0.0.1/ws", "wss://127.0.0.1/ws?",
                    "wss://127.0.0.1/ws#x", "wss://127.0.0.1/"]:
            with self.assertRaises(Fault):
                tasima._dial(url)
        for url in ["ws://localhost:1234/ws", "ws://127.0.0.1:1@other:2/ws"]:
            with self.assertRaises(Fault):
                loopback(url)
        self.a.cfg.raw["dinle"]["adres"] = "0.0.0.0"
        with self.assertRaises(Fault):
            await tasima.serve(self.a)

    async def test_retry_backoff_jitter_and_reset(self):
        delays = []
        durations = [0, 0, 0, 0, 0, 0, 59, 60, 1]

        @asynccontextmanager
        async def dial(url):
            yield socket

        class Socket:
            async def close(self, code):
                pass

        socket = Socket()

        async def handshake(*args):
            class Session:
                closed = False
            return Session()

        async def run(*coros, timeout):
            for coro in coros:
                coro.close()
            self.b.clock.advance(durations[len(delays)])
            raise OSError()

        async def sleep(delay):
            delays.append(delay)
            if len(delays) == len(durations):
                self.b.stop.set()

        with (patch.object(tasima, "_dial", dial), patch.object(tasima, "_handshake", handshake),
              patch.object(tasima, "_first", run), patch.object(asyncio, "sleep", sleep),
              patch.object(tasima.random, "uniform", side_effect=lambda low, high: high) as jitter):
            await tasima._retry(self.b)
        bases = [1, 2, 4, 8, 16, 30, 30, 1, 2]
        self.assertEqual(delays, [n * 1.25 for n in bases])
        self.assertEqual([c.args for c in jitter.call_args_list], [(0, n / 4) for n in bases])

    async def test_f1_bad_signature_retries(self):
        attempts, waits = [], []
        ctx = self.a

        class Socket:
            async def send(self, raw):
                frame = decode(raw.encode(), 2048)
                if frame["type"] == "hello":
                    self.hs = kripto.begin(ctx.me, ctx.peer, "server")
                    self.hs.accept_hello(frame)
                    self.reply = self.hs.hello()
                else:
                    self.hs.verify_auth(frame)
                    self.reply = dict(self.hs.auth(), sig="A" * 86)

            async def recv(self):
                return canonical(self.reply).decode()

            async def close(self, code):
                attempts.append(code)

        @asynccontextmanager
        async def dial(url):
            yield Socket()

        async def sleep(delay):
            waits.append(delay)
            if len(waits) == 2:
                self.b.stop.set()

        with (patch.object(tasima, "_dial", dial), patch.object(asyncio, "sleep", sleep),
              patch.object(tasima.random, "uniform", return_value=0)):
            await tasima._retry(self.b)
        self.assertEqual(attempts, [1008, 1008])
        self.assertEqual(waits, [1, 2])

    async def test_identity_failure_waits_for_change(self):
        def fail(url):
            raise Fault("auth")
        with patch.object(tasima, "_dial", side_effect=fail) as dial:
            task = asyncio.create_task(tasima.connect(self.b))
            await asyncio.sleep(0.03)
            self.b.stop.set()
            await asyncio.wait_for(task, 1)
            self.assertEqual(dial.call_count, 1)

    async def test_real_wss_trust_and_hostname(self):
        # İstemci sertifikayı reddedince sunucunun TLS kabulü de kesilir.
        loop = asyncio.get_running_loop()
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        def on_error(loop, info):
            if not isinstance(info.get("exception"), (ConnectionResetError, ssl.SSLError)):
                loop.default_exception_handler(info)
        loop.set_exception_handler(on_error)
        root = self.a.root
        ca = make_cert(root, "ca")
        for name, valid, trusted in (("valid", True, True), ("valid", True, False),
                                     ("wrong", False, True)):
            make_cert(root, name, ca, valid)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(root / name, root / (name + ".key"))
            async def handle(ws):
                await tasima.exchange(ws, self.a, "server")
            async with server.serve(handle, "127.0.0.1", 0, ssl=tls, compression=None) as listener:
                url = f"wss://127.0.0.1:{listener.sockets[0].getsockname()[1]}/ws"
                ctx = ssl.create_default_context(cafile=root / "ca" if trusted else None)
                with patch.object(ssl, "create_default_context", return_value=ctx):
                    dial = tasima._dial(url)
                self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
                self.assertTrue(ctx.check_hostname)
                self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
                self.assertIsNone(dial.proxy)
                if valid and trusted:
                    async with dial as ws:
                        await login(ws, self.b)
                else:
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        await dial


def make_cert(root, name, ca=None, valid=True):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(subject)
               .issuer_name(ca[0] if ca else subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(hours=1)).not_valid_after(now + timedelta(days=1))
               .add_extension(x509.BasicConstraints(ca=ca is None, path_length=None), critical=True))
    if ca:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca[1].public_key()), False)
        san = x509.IPAddress(ip_address("127.0.0.1")) if valid else x509.DNSName("wrong.invalid")
        builder = builder.add_extension(x509.SubjectAlternativeName([san]), critical=False)
    else:
        builder = builder.add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        builder = builder.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), True)
    cert = builder.sign(ca[1] if ca else key, hashes.SHA256())
    (root / name).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root / (name + ".key")).write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return subject, key
