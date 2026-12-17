"""Tek eşli Kovan WS taşıması. Kalıcı kuyruk ve makbuzlar Delivery'ye aittir."""

import asyncio
import logging
import random
import secrets
import ssl
from urllib.parse import urlsplit

from websockets.asyncio import client, server
from websockets.exceptions import ConnectionClosed, InvalidURI, WebSocketException
from websockets.frames import Frame, OP_CLOSE

from . import kripto
from .protokol import CONTROL, MAX_BOX, MAX_CTR, canonical, decode, reference
from .sozlesme import (
    AUTH, BUSY, CLOSED, CONFLICT, DESYNC, POLICY, SCHEMA, STORAGE, TEMPORARY,
    TIMEOUT, TOO_LARGE, Context, Fault, Socket,
)

_HANDSHAKE = 10
_RECEIPT = 45
_PING = 25
_PONG = 15
_SESSION = 86400
_BACKOFF = (1, 2, 4, 8, 16, 30)
_LOG = logging.Logger("kovan.ws")
_LOG.disabled = True
_OPTIONS = dict(max_size=MAX_BOX, max_queue=4, compression=None, open_timeout=10,
                close_timeout=5, ping_interval=None, logger=_LOG)


class _Direct(client.connect):
    def process_redirect(self, exc):
        return exc


def _connection(factory):
    # websockets 16 kendi hata açıklamasını ve eşin Close metnini de tele yazar.
    # Çıkışta yalnız kodu koru. Bozuk UTF-8 de biçim hatasıdır.
    def create(protocol, *args, **kwargs):
        send = protocol.send_frame

        def send_frame(frame):
            if frame.opcode == OP_CLOSE and frame.data:
                code = int.from_bytes(frame.data[:2], "big")
                if code == 1007:
                    code = 1002
                frame = Frame(OP_CLOSE, code.to_bytes(2, "big"))
            send(frame)

        protocol.send_frame = send_frame
        return factory(protocol, *args, **kwargs)
    return create


def _upgrade(ws, request):
    forbidden = ("Origin", "Sec-WebSocket-Protocol", "Sec-WebSocket-Extensions")
    if request.path != "/ws" or any(h in request.headers for h in forbidden):
        return ws.respond(400, "")


def _dial(url):
    try:
        uri = urlsplit(url)
        valid = (uri.scheme == "wss" and uri.hostname and uri.username is None
                 and uri.path == "/ws" and "?" not in url and "#" not in url
                 and uri.port != 0 and not any(c.isspace() for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise Fault(POLICY)
    tls = ssl.create_default_context()
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    return _Direct(url, proxy=None, ssl=tls, server_hostname=uri.hostname,
                   create_connection=_connection(client.ClientConnection), **_OPTIONS)


async def _read(ws, limit):
    data = await ws.recv()
    if not isinstance(data, str):
        raise Fault(SCHEMA)
    return decode(data.encode(), limit)


async def _send(ws, frame):
    await ws.send(canonical(frame).decode())


class _Gate:
    """Dinleyiciye ait. Doğrulama ile yer ayırma arasında await yoktur."""

    def __init__(self):
        self.active = None
        self.pending = set()

    def claim(self, ws):
        if ws not in self.pending or self.active is not None:
            raise Fault(POLICY)
        self.active = ws
        self.pending.remove(ws)


async def _handshake(ws, ctx, role, gate):
    if ctx.peer is None:
        raise Fault(AUTH, "identity")
    try:
        hs = kripto.begin(ctx.me, ctx.peer, role)
    except Fault as exc:
        raise Fault(exc.code, "identity") from None
    if role == "client":
        await _send(ws, hs.hello())
        hs.accept_hello(await _read(ws, 2048))
        await _send(ws, hs.auth())
        hs.verify_auth(await _read(ws, 2048))
    else:
        hs.accept_hello(await _read(ws, 2048))
        await _send(ws, hs.hello())
        hs.verify_auth(await _read(ws, 2048))
        if gate is not None:
            gate.claim(ws)
        await _send(ws, hs.auth())
    return hs.finish()


async def _pings(ws):
    # Socket sınırında tek zamanlayıcı. Pong bir teslim makbuzu değildir.
    async def ping():
        pong = await ws.ping(secrets.token_bytes(4))
        await pong

    loop = asyncio.get_running_loop()
    due = loop.time() + _PING
    while True:
        await asyncio.sleep(max(0, due - loop.time()))
        due = loop.time() + _PING
        await asyncio.wait_for(ping(), _PONG)


def _ends(body):
    return (body["type"] == "error" or
            body["type"] == "nack" and body["data"]["code"] in (BUSY, STORAGE))


class _Flow:
    def __init__(self, ws, ctx, session):
        self.ws, self.ctx, self.session = ws, ctx, session
        self.controls = asyncio.Queue(maxsize=1)
        self.pending = None
        self.deadline = None

    async def _finish_disk(self, operation):
        # Teslim disk işini bir iş parçacığında sürdürebilir. Durdururken
        # işlemin sonucunu bekle, kapanan oturumda yeni ACK yazma.
        task = asyncio.create_task(operation)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def read(self):
        while not self.ctx.stop.is_set():
            box = await _read(self.ws, MAX_BOX)
            if self.ctx.stop.is_set():
                return
            if self.deadline is not None and self.ctx.clock.monotonic() >= self.deadline:
                raise Fault(TIMEOUT)
            record = kripto.open_box(self.session, self.ctx.peer, box)
            body = record.body
            if body["type"] in CONTROL:
                current = self.pending is not None and body["data"].get("ref") == self.pending
                if body["type"] == "nack" and body["data"]["code"] in TEMPORARY and not current:
                    raise Fault(POLICY)
                if body["type"] == "file.ack":
                    await self._finish_disk(asyncio.to_thread(self.ctx.delivery.confirm, record))
                else:
                    self.ctx.delivery.confirm(record)
                if _ends(body):
                    raise Fault(CLOSED)
                # Eski bir makbuz uçuşta olan yeni kaydı serbest bırakmaz.
                if current:
                    self.pending = self.deadline = None
            else:
                reply = await self._finish_disk(self.ctx.delivery.receive(record))
                await self.controls.put(reply)
                if _ends(reply.body):
                    self.ctx.wake.set()
                    await self.controls.join()
                    raise Fault(CLOSED)
            self.ctx.wake.set()
            if self.session.rx_ctr >= MAX_CTR:
                raise Fault(CLOSED)

    async def write(self):
        ctx = self.ctx
        ready = None
        while not ctx.stop.is_set():
            ctx.wake.clear()
            now = ctx.clock.monotonic()
            if self.deadline is not None and now >= self.deadline:
                raise Fault(TIMEOUT)
            if ready is None and self.pending is None and self.controls.empty():
                ready = await self._finish_disk(asyncio.to_thread(ctx.delivery.next_record))
            # Disk beklerken gelen makbuz da hazır veriden önce gider.
            control = not self.controls.empty()
            if control:
                record = self.controls.get_nowait()
            else:
                record, ready = ready, None
            if record is None:
                delay = None if self.deadline is None else self.deadline - now
                await asyncio.wait_for(ctx.wake.wait(), delay)
                continue
            if getattr(ctx, "fault", None) or ctx.stop.is_set():
                return
            if not control:
                self.pending = reference(record.body)
                self.deadline = ctx.clock.monotonic() + _RECEIPT
            box = kripto.seal(self.session, record)
            delay = _RECEIPT if self.deadline is None else self.deadline - ctx.clock.monotonic()
            await asyncio.wait_for(_send(self.ws, box), delay)
            if control:
                self.controls.task_done()
                if _ends(record.body):
                    raise Fault(CLOSED)
            if self.session.tx_ctr >= MAX_CTR:
                raise Fault(CLOSED)


async def _first(*coroutines, timeout=None):
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            raise Fault(TIMEOUT)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _exchange(ws, ctx, role, gate=None):
    code = 1000
    session = None
    healthy = False
    try:
        if gate is not None:
            if gate.active is not None or len(gate.pending) >= 4:
                raise Fault(POLICY)
            gate.pending.add(ws)
        session = await asyncio.wait_for(_handshake(ws, ctx, role, gate), _HANDSHAKE)
        start = ctx.clock.monotonic()
        flow = _Flow(ws, ctx, session)
        ctx.connected = True
        try:
            await _first(flow.read(), flow.write(), _pings(ws), ctx.stop.wait(),
                         timeout=_SESSION)
        finally:
            ctx.connected = False
            session.closed = True
            healthy = ctx.clock.monotonic() - start >= 60
        if ctx.stop.is_set():
            code = 1001
    except asyncio.CancelledError:
        code = 1001
        raise
    except Fault as exc:
        code = {SCHEMA: 1002, TOO_LARGE: 1009, CLOSED: 1001, TIMEOUT: 1001,
                STORAGE: 1001, BUSY: 1001}.get(exc.code, 1008)
        if session is None and exc.code == TIMEOUT:
            code = 1008
        if role == "client" and (exc.code in (CONFLICT, DESYNC)
                                 or exc.code == AUTH and exc.field == 'identity'):
            raise Fault(exc.code) from None
    except asyncio.TimeoutError:
        code = 1008 if session is None else 1001
    except Exception:
        # WebSocket hataları kapanış metni veya ham ağ hatası taşıyabilir.
        code = 1001
    finally:
        if gate is not None:
            gate.pending.discard(ws)
            if gate.active is ws:
                gate.active = None
        try:
            await ws.close(code)
        except (ConnectionClosed, OSError):
            pass
    return healthy


async def exchange(ws: Socket, ctx: Context, role: str) -> None:
    await _exchange(ws, ctx, role)


def _listen(ctx):
    bind = ctx.cfg.raw["dinle"]
    if ctx.mode != "server" or bind["adres"] != "127.0.0.1" or bind["yol"] != "/ws":
        raise Fault(POLICY)
    gate = _Gate()

    async def handle(ws):
        await _exchange(ws, ctx, "server", gate)

    return server.serve(handle, "127.0.0.1", bind["port"], process_request=_upgrade,
                        create_connection=_connection(server.ServerConnection), **_OPTIONS)


async def serve(ctx: Context) -> None:
    if ctx.peer is None or ctx.stop.is_set():
        return
    async with _listen(ctx):
        await ctx.stop.wait()


async def _retry(ctx):
    step = 0
    while not ctx.stop.is_set():
        cfg = ctx.cfg
        try:
            async with _dial(cfg.raw["es"]["url"]) as ws:
                if await _exchange(ws, ctx, "client"):
                    step = 0
        except (Fault, InvalidURI, ssl.SSLCertVerificationError, ValueError):
            while ctx.cfg is cfg and not ctx.stop.is_set():
                await asyncio.sleep(1)
            step = 0
            continue
        except (OSError, WebSocketException, asyncio.TimeoutError):
            pass
        if not ctx.stop.is_set():
            base = _BACKOFF[step]
            await asyncio.sleep(base + random.uniform(0, base * 0.25))
            step = min(step + 1, len(_BACKOFF) - 1)


async def connect(ctx: Context) -> None:
    if ctx.mode != "client":
        raise Fault(POLICY)
    if ctx.peer is not None and not ctx.stop.is_set():
        await _first(_retry(ctx), ctx.stop.wait())
