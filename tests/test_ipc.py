import asyncio
import hashlib
import io
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from kovan import ayar, ipc
from kovan.cerceve import read_frame, write_frame
from kovan.protokol import b64
from kovan.sozlesme import Fault
from tests.destek import HEX, ID, OTHER_ID, temp_root


class UnixServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = stack.enter_context(temp_root())
        path = self.root / "run/kovan.sock"
        stack.enter_context(patch.object(ipc, "SOCKET", path))
        stack.enter_context(patch.object(ayar.SYSTEM, "strict", False))
        stack.enter_context(patch.object(ayar, "check_server"))
        self.calls = []
        self.result = {"n": 1, "id": ID}
        self.failure = None
        self.payload = b"test"
        self.bad_hash = self.bad_id = False
        server = await asyncio.start_unix_server(self.handle, path)
        path.chmod(0o660)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)

    async def handle(self, reader, writer):
        try:
            request = await read_frame(reader)
            op, args = request["op"], request["args"]
            self.calls.append((op, args))
            rid = OTHER_ID if self.bad_id else request["rid"]
            async def send(data, error=None):
                await write_frame(writer, dict(rid=rid, ok=error is None, data=data, error=error, v=1))
            if self.failure:
                await send(None, dict(code=self.failure, field=None))
            elif op == "draft.file":
                await send({})
                self.received = b"".join([b async for b in ipc._blocks(reader, rid, args["size"])])
                await send(self.result)
            elif op == "fetch":
                size = len(self.payload)
                digest = hashlib.sha256(self.payload).hexdigest()
                await send(dict(self.result, size=size, sha256=digest))
                if size:
                    await write_frame(writer, dict(rid=rid, offset=0, bytes=b64(self.payload)))
                await write_frame(writer, dict(rid=rid, size=size, sha256=HEX if self.bad_hash else digest))
            elif op == "watch":
                await send({})
                await send(dict(kind="message", item_id=ID, created=0, cursor=8))
            else:
                await send(self.result)
        finally:
            writer.close()


class Protocol(UnixServer):
    async def test_rid(self):
        self.assertEqual(await ipc.call("status", {}), self.result)
        self.bad_id = True
        with self.assertRaises(Fault):
            await ipc.call("status", {})

    async def test_usage_bounds(self):
        args = dict(trigger_id=ID, lease=b64(bytes(32)), code="timeout")
        ipc.validate("job.fail", dict(args, usage=dict(input_tokens=1, output_tokens=0)))
        for value in (0, 2**40, -1, True):
            with self.assertRaises(Fault):
                ipc.validate("job.fail", dict(args, usage=dict(input_tokens=value, output_tokens=0)))

    async def test_closed_args(self):
        for op, args in (("admin.rev", {"uid": 0}), ("read", {"adet": True}),
                         ("approve", {"id": ID, "ozet": "x"}), ("cancel", {"id": "123"}),
                         ("job.take", {"lease": "x"}), ("watch", {"bekle": 0}),
                         ("run", {}), ("fetch", {"id": ID, "hedef": "/tmp/file"}),
                         ("mark", {"items": [{"n": 1}]})):
            with self.subTest(op=op), self.assertRaises(Fault):
                ipc.validate(op, args)

    async def test_upload_blocks(self):
        for n in [0, 1, ipc.BLOCK-1, ipc.BLOCK, ipc.BLOCK+1]:
            args = dict(size=n, name="f", kod=False, konu=None, otomatik=False)
            raw = b"x"*n
            self.assertEqual(await ipc.upload(args, io.BytesIO(raw)), self.result)
            self.assertEqual(self.received, raw)

    async def test_download_integrity(self):
        self.bad_hash = True
        with self.assertRaisesRegex(Fault, "hash_mismatch"):
            await ipc.fetch({"id": ID}, io.BytesIO())

    async def test_bad_offset(self):
        reader = asyncio.StreamReader()
        from kovan.protokol import canonical
        raw = canonical(dict(rid=ID, offset=1, bytes="eA"))
        reader.feed_data(len(raw).to_bytes(4, "big") + raw)
        with self.assertRaises(Fault):
            await anext(ipc._blocks(reader, ID, 1))

    async def test_watch(self):
        events = ipc.subscribe(7)
        self.assertEqual((await anext(events)).cursor, 8)
        await events.aclose()
        self.assertEqual(self.calls, [("watch", {"sonra": 7})])

    async def test_bad_fd(self):
        with self.assertRaises(Fault):
            await ipc.listen(type("Ctx", (), {"root": self.root}), 123)


class LocalAPI(unittest.IsolatedAsyncioTestCase):
    async def test_f1_watch_extra_input_and_uid_limit(self):
        from types import SimpleNamespace
        from kovan.sozlesme import Peer
        from unittest.mock import AsyncMock, Mock
        store = Mock()
        store.query.return_value = {"items": []}
        ctx = SimpleNamespace(store=store, stop=asyncio.Event(), cfg=None)
        peer = Peer(3, 13, 1)

        async def watch(reader):
            await ipc._events(ctx, peer, {"sonra": 0}, ID, reader, None)

        with patch.object(ayar, "authorize"), patch.object(ipc, "_send", AsyncMock()):
            reader = asyncio.StreamReader()
            reader.feed_data(b"x")
            reader.feed_eof()
            await asyncio.wait_for(watch(reader), 1)
            extra = asyncio.StreamReader()
            extra.feed_data(b"x")
            await asyncio.wait_for(watch(extra), 1)
            readers = [asyncio.StreamReader() for _ in range(4)]
            tasks = [asyncio.create_task(watch(r)) for r in readers]
            try:
                await asyncio.sleep(0)
                with self.assertRaisesRegex(Fault, "busy"):
                    await asyncio.wait_for(watch(asyncio.StreamReader()), 1)
            finally:
                for r in readers:
                    r.feed_eof()
                await asyncio.wait_for(asyncio.gather(*tasks), 1)
            clean = asyncio.StreamReader()
            clean.feed_eof()
            await asyncio.wait_for(watch(clean), 1)

    async def test_f1_rejected_upload_removed(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from kovan.depo import Store
        from kovan.sozlesme import Config, Peer
        from tests.destek import FakeClock
        from tests.test_ayar import Accounts

        with temp_root() as root, patch.object(ayar, "SYSTEM", Accounts()):
            cfg = Config(dict(yerel=dict(ajan="ajan", sahip="ajan", kosucu="runner"),
                              onay_kipi="ayni-hesap", otomatik=dict(acik=True, izinler=dict(
                                  dosya=True, kod=False)),
                              dosya=dict(azami_mib=1, parca_kib=64, bosluk_mib=1)), HEX)
            store = Store.create(root, FakeClock())
            self.addCleanup(store.close)
            ctx = SimpleNamespace(cfg=cfg, root=root, store=store)
            args = dict(name="x", size=3, konu=None, kod=False, otomatik=True)

            async def source(*args):
                yield b"abc"

            with patch.object(ipc, "_send", AsyncMock()), patch.object(ipc, "_blocks", source):
                with self.assertRaisesRegex(Fault, "policy"):
                    await ipc._handle(ctx, Peer(3, 13, 1), "draft.file", args, None, None, ID)
            self.assertFalse(list((root/"var/lib/kovan/giden").iterdir()))

    async def test_authorization_before_dispatch(self):
        import socket
        import sys
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from kovan.sozlesme import Config, Peer
        from tests.test_ayar import Accounts

        cfg = Config(dict(yerel=dict(ajan="ajan", sahip="owner", kosucu="runner"),
                          onay_kipi="sahip-hesabi"), HEX)
        dispatch = AsyncMock(return_value={"ok": True})
        async def request(peer, op, args):
            a, b = socket.socketpair()
            reader, writer = await asyncio.open_unix_connection(sock=a)
            server, sink = await asyncio.open_unix_connection(sock=b)
            try:
                await write_frame(writer, dict(v=1, rid=ID, op=op, args=args))
                with patch.object(ayar, "peercred", return_value=peer):
                    await ipc._serve(SimpleNamespace(cfg=cfg), server, sink)
                return await read_frame(reader)
            finally:
                writer.close()
                await writer.wait_closed()
                await sink.wait_closed()

        with patch.object(ayar, "SYSTEM", Accounts()), patch.dict(
                sys.modules, {"kovan.uygulama": SimpleNamespace(dispatch=dispatch)}):
            agent = Peer(3, 13, 1)
            self.assertFalse((await request(agent, "approve", dict(id=ID, ozet=HEX)))["ok"])
            self.assertFalse((await request(Peer(3, 999, 1), "status", {}))["ok"])
            self.assertFalse((await request(agent, "status", {"uid": 4}))["ok"])
            self.assertFalse((await request(agent, "admin.rev", {}))["ok"])
            dispatch.assert_not_called()
            self.assertTrue((await request(agent, "status", {}))["ok"])
            dispatch.assert_awaited_once()

    async def test_stage_and_verify_before_approval(self):
        import socket
        import sys
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from kovan.depo import Store
        from kovan.sozlesme import Config, Peer
        from tests.destek import FakeClock
        from tests.test_ayar import Accounts

        with temp_root() as root:
            cfg = Config(dict(yerel=dict(ajan="ajan", sahip="ajan", kosucu="runner"),
                              onay_kipi="ayni-hesap", otomatik={"acik": False},
                              dosya=dict(azami_mib=1, parca_kib=64, bosluk_mib=1)), HEX)
            clock = FakeClock()
            store = Store.create(root, clock)
            self.addCleanup(store.close)
            ctx = SimpleNamespace(cfg=cfg, root=root, store=store, clock=clock)
            dispatch = AsyncMock(return_value={"n": 1})
            async def upload(auto):
                a, b = socket.socketpair()
                reader, writer = await asyncio.open_unix_connection(sock=a)
                server, sink = await asyncio.open_unix_connection(sock=b)
                task = asyncio.create_task(ipc._serve(ctx, server, sink))
                try:
                    args = dict(name="example", size=3, konu=None, kod=False, otomatik=auto)
                    await write_frame(writer, dict(v=1, rid=ID, op="draft.file", args=args))
                    await ipc._response(reader, ID)
                    await ipc._stream(writer, ID, io.BytesIO(b"abc"), 3)
                    return await ipc._response(reader, ID)
                finally:
                    writer.close()
                    await task
                    await sink.wait_closed()

            with patch.object(ayar, "SYSTEM", Accounts()), patch.object(
                    ayar, "peercred", return_value=Peer(3, 13, 1)), patch.dict(
                    sys.modules, {"kovan.uygulama": SimpleNamespace(dispatch=dispatch)}):
                with self.assertRaisesRegex(Fault, "policy"):
                    await upload(True)
                self.assertEqual(await upload(False), {"n": 1})
            staged = dispatch.await_args.args[-1]["staged"]
            self.assertEqual(staged["data"]["kind"], "code")
            fid = staged["id"]
            def insert(tx):
                tx.execute("INSERT INTO streams VALUES(?,?,?,'server',1,1,'active',NULL,0)",
                           (HEX, HEX, "f"*64))
                tx.execute("""INSERT INTO items(s,id,dir,type,state,created,origin)
                           VALUES(?,?,'out','file.offer','draft',0,'human')""", (HEX, fid))
                tx.execute("""INSERT INTO files VALUES(?,?,'example','application/octet-stream',
                           'code',3,65536,?,0,'staged',NULL,0)""", (HEX, fid, staged["data"]["sha256"]))
            store.write(insert)
            await ipc._check_file(ctx, 1)
            (root/"var/lib/kovan/giden"/fid).write_bytes(b"abd")
            with self.assertRaisesRegex(Fault, "hash_mismatch"):
                await ipc._check_file(ctx, fid)
            store.close()
