"""İki ayrı anahtar, DB, IPC soketi ve gerçek şifreli WebSocket oturumu."""

import asyncio
import hashlib
import io
import json
import os
import signal
import socket
import sys
import unittest
from contextlib import ExitStack, asynccontextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from websockets.exceptions import ConnectionClosed

from kovan import ayar, cli, daemon, ipc, isci, kripto, oto, tasima, telegram
from kovan.protokol import canonical
from kovan.sozlesme import Clock, Fault, Peer
from tests.destek import TOOL, temp_root
from tests.test_ayar import Accounts, EXAMPLE
from tests.test_tasima import loopback, send


def write(path, data):
    tmp = path.with_suffix(".new")
    tmp.write_bytes(canonical(data))
    tmp.chmod(0o640)
    tmp.replace(path)


def one(ctx, sql, *args):
    return ctx.store.write(lambda tx: tx.one(sql, args))


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.02)
    await asyncio.wait_for(wait(), 12)


class Pair(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        self.enter = enter
        a, b = enter(temp_root()), enter(temp_root())
        enter(patch.object(ayar, "SYSTEM", Accounts()))
        enter(patch.object(ayar, "check_server", lambda sock, name=None: None))
        enter(patch.object(ayar, "peercred", return_value=Peer(3, 13, 1)))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws"
        self.sessions = []

        @asynccontextmanager
        async def dial(url):
            self.assertEqual(url, "wss" + self.url[2:])
            async with loopback(self.url) as ws:
                self.sessions.append(ws)
                yield ws

        enter(patch.object(tasima, "_dial", dial))
        enter(patch.object(tasima, "_BACKOFF", (0.05,)))
        keys = [cli._offline(root, "generate", {"yenile": False}) for root in (a, b)]
        stream = kripto.stream_id(*(key["kid"] for key in keys))
        self.config = {}
        for root, key, mode in ((a, keys[1], "server"), (b, keys[0], "client")):
            cli._offline(root, "activate", dict(s=stream, kid=key["kid"], mode=mode))
            cfg = self.config[root] = json.loads(EXAMPLE.read_text())
            cfg["es"].update({k: key[k] for k in ("ed_public", "x_public", "ed_fp", "x_fp")})
            cfg["dinle"]["port"] = port
            cfg["es"]["url"] = f"wss://127.0.0.1:{port}/ws"
            cfg["otomatik"].update(kasa=None, acik=root == b, konu_tur_siniri=1, gunluk_sinir=3)
            cfg["otomatik"]["izinler"]["arac_sun"] = True
            write(root / "etc/kovan/ayarlar.json", cfg)
            tool = dict(TOOL, argv=[str(Path("/usr/bin/date").resolve()), "-u", "+%Y-%m-%d"], cwd="/usr",
                        timeout_s=3, max_output=1024, otomatik_izinli=True)
            write(root / "etc/kovan/araclar.json", dict(surum=1, araclar=[tool] if root == b else []))
        self.a = daemon.build("server", a, Clock())
        self.b = daemon.build("client", b, Clock())
        self.tasks = {}
        self.addAsyncCleanup(self.shutdown)
        self.start(self.a)
        self.start(self.b)
        await self.ready()

    def start(self, ctx):
        self.assertIsNone(ctx.fault, ctx.fault and ctx.fault.field)
        self.tasks[ctx.mode] = asyncio.create_task(daemon.run(ctx))

    async def ready(self):
        # Her iki ilan da alınmış ve makbuzları kalıcılaşmış olmalı.
        await until(lambda: self.a.connected and self.b.connected and all(
            one(c, """SELECT 1 FROM catalogs WHERE dir='in' AND EXISTS
                   (SELECT 1 FROM outbox WHERE type='tool.list' AND state='acked')""")
            for c in (self.a, self.b)))

    async def shutdown(self):
        self.a.stop.set()
        self.b.stop.set()
        await asyncio.wait_for(asyncio.gather(*self.tasks.values()), 10)

    async def restart_b(self):
        self.b.stop.set()
        await self.tasks["client"]
        self.b = daemon.build("client", self.b.root, Clock())
        self.start(self.b)
        await self.ready()

    async def rpc(self, ctx, op, **args):
        with patch.object(ipc, "SOCKET", ctx.root / "run/kovan.sock"):
            return await ipc.call(op, args)

    async def approve(self, ctx, draft):
        preview = await self.rpc(ctx, "preview", id=draft["n"])
        self.assertEqual(preview, draft)
        approved = await self.rpc(ctx, "approve", id=draft["id"], ozet=draft["ozet"])
        self.assertEqual(approved["state"], "queued")

    async def message(self, ctx, text="Merhaba", reply=None):
        draft = await self.rpc(ctx, "draft.msg", baslik="Konu", metin=text, yanit=reply)
        await self.approve(ctx, draft)
        await until(lambda: one(ctx, "SELECT state FROM items WHERE id=?", draft["id"])["state"] == "acked")
        return draft["id"]

    async def test_messages_mark_reply_and_ack_loss(self):
        a, b = self.a, self.b
        receipts = []
        receive = b.delivery.receive

        async def lose_first(record):
            receipt = await receive(record)
            if record.body["type"] == "msg":
                receipts.append(receipt)
                if len(receipts) == 1:
                    self.sessions[-1].transport.abort()
            return receipt

        with patch.object(b.delivery, "receive", lose_first):
            mid = await self.message(a)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(one(b, "SELECT count(*) AS n FROM auto_jobs")["n"], 1)
        item, = (await self.rpc(b, "read"))["items"]
        self.assertEqual((item["id"], item["content"]["text"]), (mid, "Merhaba"))
        await self.rpc(b, "mark", items=[dict(n=item["n"], version=item["version"])])
        self.assertEqual((await self.rpc(b, "read"))["items"], [])
        reply = await self.message(b, "Selam", item["n"])
        result, = (await self.rpc(a, "read"))["items"]
        self.assertEqual((result["id"], result["thread"], result["content"]["reply_to"]),
                         (reply, mid, mid))
        self.assertTrue((await self.rpc(a, "status"))["connected"])

    async def test_worker_rpc_and_result(self):
        a, b = self.a, self.b
        tools = await self.rpc(a, "tools", karsi=True)
        self.assertEqual(tools["tools"], [dict(TOOL, otomatik_izinli=True)])
        path = b.root / "run/kovan-arac.sock"
        self.enter(patch.object(isci, "_SOCKET", path))
        self.enter(patch.object(isci, "_CATALOG", b.root / "etc/kovan/araclar.json"))
        self.enter(patch.object(ayar, "check_service"))
        draft = await self.rpc(a, "draft.call", name="saat", parametre={})
        observed = []

        async def accept(reader, writer):
            observed.append(one(b, "SELECT state FROM calls WHERE id=?", draft["id"])["state"])
            await isci._handle(reader, writer)

        async with await asyncio.start_unix_server(accept, path):
            path.chmod(0o660)
            await self.approve(a, draft)
            await until(lambda: one(a, "SELECT 1 FROM calls WHERE state='completed'"))
        self.assertEqual(observed, ["running"])
        item, = (await self.rpc(a, "read"))["items"]
        result = item["content"]["result"]
        self.assertEqual(result["status"], "ok")
        self.assertRegex(result["stdout"], r"^\d{4}-\d\d-\d\d\n$")
        self.assertEqual((await self.rpc(b, "auto.status"))["used"], 1)
        await until(lambda: one(b, "SELECT 1 FROM calls WHERE state='closed'"))

    async def test_file_resume_fetch_and_purge(self):
        a, b = self.a, self.b
        source = os.urandom(3 << 20)
        digest = hashlib.sha256(source).hexdigest()
        with patch.object(ipc, "SOCKET", a.root / "run/kovan.sock"):
            draft = await ipc.upload(dict(name="sample.bin", size=len(source), kod=False,
                                          konu=None, otomatik=False), io.BytesIO(source))
        fid = draft["id"]
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.rpc(a, "purge", id=fid)
        offsets = []
        receive = b.delivery.receive

        async def drop(record):
            receipt = await receive(record)
            if record.body["type"] == "file.chunk":
                offsets.append(record.body["data"]["offset"])
                if len(offsets) == 2:
                    self.sessions[-1].transport.abort()
            return receipt

        with patch.object(b.delivery, "receive", drop):
            await self.approve(a, draft)
            await until(lambda: one(a, "SELECT 1 FROM files WHERE state='complete'"))
        self.assertEqual(offsets, [0, 1 << 20, 1 << 20, 2 << 20])
        self.assertEqual(one(b, "SELECT count(*) AS n FROM inbox WHERE type='file.chunk'")["n"], 3)
        file, = (await self.rpc(b, "files"))["items"]
        self.assertEqual((file["state"], file["sha256"], file["next"]), ("complete", digest, len(source)))
        target = b.root / "copy"
        with patch.object(ipc, "SOCKET", b.root / "run/kovan.sock"), redirect_stdout(io.StringIO()):
            await cli._execute("fetch", dict(id=file["n"], hedef=str(target)), True)
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), digest)
        for ctx, name in ((a, "giden"), (b, "gelen")):
            self.assertEqual((await self.rpc(ctx, "status"))["disk"][name], len(source))
        self.assertEqual(await self.rpc(b, "purge", id=file["n"]), {"purged": 1})
        with patch.object(ipc, "SOCKET", b.root / "run/kovan.sock"):
            with self.assertRaisesRegex(Fault, "conflict"):
                await ipc.fetch({"id": fid}, io.BytesIO())
        self.assertEqual(await self.rpc(a, "purge", once=1), {"purged": 0})
        a.store.write(lambda tx: tx.execute("UPDATE files SET updated=0", ()))
        self.assertEqual(await self.rpc(a, "purge", once=1), {"purged": 1})
        await self.restart_b()
        for ctx, name in ((a, "giden"), (self.b, "gelen")):
            self.assertEqual((await self.rpc(ctx, "status"))["disk"][name], 0)
            self.assertEqual((await self.rpc(ctx, "files"))["items"][0]["state"], "purged")
        self.assertEqual(target.read_bytes(), source)

    async def test_model_sor_and_limits(self):
        a, b = self.a, self.b
        script = b.root / "claude"
        script.write_text(f"#!{sys.executable}\n" + """
import json, sys
msg = json.load(sys.stdin)["message"]
action = {"type":"msg", "text":"Merhaba!"}
if msg["text"] == "özel":
    action = {"type":"sor", "text":"Öneri", "neden":"özel"}
print(json.dumps(dict(type="result", subtype="success", is_error=False, result=json.dumps(action))))
""")
        script.chmod(0o700)
        (b.root / "empty").mkdir()
        self.enter(patch.object(oto, "PROFILE", b.root))
        self.enter(patch.object(oto, "_profile"))
        self.enter(patch.dict(os.environ, PATH=str(b.root)))
        notices = []
        self.enter(patch.object(telegram, "_post", lambda root, text, deadline: notices.append(text) or "sent"))
        secret = b.root / "etc/kovan/telegram.json"
        secret.write_bytes(canonical(dict(bot_token="test", chat_id="1")))
        secret.chmod(0o600)
        self.config[b.root]["telegram"]["acik"] = True
        await self.reload_b()

        async def work():
            job = await self.rpc(b, "job.take")
            self.assertTrue(job)
            with patch.object(ipc, "SOCKET", b.root / "run/kovan.sock"):
                await oto._work(job)

        root = await self.message(a)
        await work()
        await until(lambda: one(a, "SELECT 1 FROM messages WHERE reply_to=?", root))
        self.assertEqual((await self.rpc(a, "read"))["items"][0]["content"]["text"], "Merhaba!")
        await self.message(a, "yeniden", root)
        self.assertFalse(await self.rpc(b, "job.take"))
        with self.assertRaisesRegex(Fault, "policy"):
            await self.rpc(b, "draft.msg", baslik="Konu", metin="otomatik", yanit=root, otomatik=True)
        await self.rpc(b, "auto.resume", id=root)
        await self.message(a, "özel", root)
        await work()
        draft = one(b, "SELECT id FROM items WHERE state='draft'")
        view = await self.rpc(b, "preview", id=draft["id"])
        self.assertEqual(view["intent"]["data"]["text"], "Öneri")
        self.assertEqual((await self.rpc(b, "auto.status"))["used"], 1)
        await self.message(a, "iki", root)
        await work()
        await self.approve(b, view)
        await self.message(a, "üç", root)
        await work()
        await self.message(a, "başka konu")
        self.assertFalse(await self.rpc(b, "job.take"))
        self.assertEqual((await self.rpc(b, "auto.status"))["used"], 3)
        await until(lambda: notices.count("Kovan · konu sınırı") == 3 and "Kovan · sınır 3/3" in notices)
        self.assertEqual(one(b, "SELECT count(*) AS n FROM events WHERE kind='limit'")["n"], 4)
        self.assertIn(f"Kovan #{view['n']} · onay", notices)

    async def reload_b(self):
        b = self.b
        old = b.cfg
        write(b.root / "etc/kovan/ayarlar.json", self.config[b.root])
        signal.raise_signal(signal.SIGHUP)
        await until(lambda: b.cfg is not old and not b.fault)

    async def test_fail_closed_repair_and_restart(self):
        b = self.b
        await self.message(self.a)
        job = await self.rpc(b, "job.take")
        await self.restart_b()
        b = self.b
        self.assertEqual(one(b, "SELECT state FROM auto_jobs")["state"], "failed")
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.rpc(b, "job.finish", **{k: job[k] for k in ("trigger_id","lease","policy_rev")},
                           action={"type": "none"})
        await self.message(self.a)
        write(b.root / "etc/kovan/ayarlar.json", {})
        signal.raise_signal(signal.SIGHUP)
        await until(lambda: b.fault and not b.connected)
        self.assertEqual((await self.rpc(b, "status"))["error"]["field"], "ayarlar")
        with self.assertRaisesRegex(Fault, "config"):
            await self.rpc(b, "read")
        await self.reload_b()
        await self.ready()
        self.assertFalse(await self.rpc(b, "job.take"))

    async def test_wrong_key(self):
        self.b.stop.set()
        await self.tasks["client"]
        await until(lambda: not self.a.connected)
        async with loopback(self.url) as ws:
            fake = kripto.begin(kripto.generate(), self.b.peer, "client")
            await send(ws, fake.hello())
            with self.assertRaises(ConnectionClosed):
                await ws.recv()
            self.assertEqual(ws.close_code, 1008)
        self.assertFalse(self.a.connected)

    async def test_owner_and_cli(self):
        cfg = self.config[self.b.root]
        cfg["yerel"]["sahip"] = "owner"
        cfg["onay_kipi"] = "sahip-hesabi"
        cfg["otomatik"]["kasa"] = "/home/hidden/vault"
        await self.reload_b()
        for op in ("purge", "auto.resume"):
            with self.assertRaisesRegex(Fault, "auth"):
                await self.rpc(self.b, op, id=1)
        with patch.object(ayar, "peercred", return_value=Peer(4, 14, 1)):
            self.assertEqual(await self.rpc(self.b, "purge", once=2), {"purged": 0})
        for cmd, op, args in (("oto devam 1", "auto.resume", {"id": 1}),
                              ("dosya temizle 2", "purge", {"id": 2}),
                              ("dosya temizle --once 3", "purge", {"once": 3})):
            parsed = vars(cli._parser().parse_args(cmd.split()))
            self.assertEqual(parsed.pop("op"), op)
            with patch.object(ipc, "call", return_value={}) as call, redirect_stdout(io.StringIO()):
                parsed.pop("json")
                await cli._execute(op, parsed, True)
                call.assert_awaited_once_with(op, args)

    async def test_failed_transfer_purge_and_precommit_retry(self):
        a, b = self.a, self.b
        with patch.object(ipc, "SOCKET", a.root / "run/kovan.sock"):
            draft = await ipc.upload(dict(name="tiny", size=3, kod=False, konu=None, otomatik=False),
                                     io.BytesIO(b"abc"))
        fid = draft["id"]
        part = b.root / "var/lib/kovan/gelen" / (fid + ".part")
        receive = b.delivery.receive
        attempts = []

        async def interrupt(record):
            if record.body["type"] == "file.chunk":
                attempts.append(record)
                if len(attempts) == 1:
                    self.sessions[-1].transport.abort()
                    raise Fault("closed")
            if record.body["type"] == "file.done":
                part.write_bytes(b"bad")
            return await receive(record)

        with patch.object(b.delivery, "receive", interrupt):
            await self.approve(a, draft)
            await until(lambda: one(a, "SELECT 1 FROM files WHERE state='failed'"))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(part.read_bytes(), b"bad")
        self.assertEqual((await self.rpc(b, "files"))["items"][0]["state"], "failed")
        await self.rpc(b, "purge", id=fid)
        self.assertFalse(part.exists())
        self.assertTrue((a.root / "var/lib/kovan/giden" / fid).exists())

    async def test_interrupted_worker_never_reruns(self):
        a, b = self.a, self.b
        started = asyncio.Event()

        async def hold(call):
            started.set()
            await asyncio.Event().wait()

        with patch.object(isci, "request", side_effect=hold) as request:
            draft = await self.rpc(a, "draft.call", name="saat", parametre={})
            await self.approve(a, draft)
            await asyncio.wait_for(started.wait(), 3)
            self.assertEqual(one(b, "SELECT state FROM calls")["state"], "running")
            await self.restart_b()
            await until(lambda: one(a, "SELECT 1 FROM calls WHERE state='completed'"))
            request.assert_awaited_once()
        item, = (await self.rpc(a, "read"))["items"]
        self.assertEqual(item["content"]["result"]["status"], "interrupted")

    async def test_owner_denial_and_changed_catalog(self):
        a, b = self.a, self.b
        self.config[b.root]["otomatik"]["izinler"]["arac_sun"] = False
        await self.reload_b()
        for expected in ("denied", "invalid"):
            draft = await self.rpc(a, "draft.call", name="saat", parametre={})
            await self.approve(a, draft)
            fid = draft["id"]
            await until(lambda: one(b, "SELECT 1 FROM calls WHERE id=? AND state='pending_owner'", fid))
            plan = await self.rpc(b, "preview", id=fid)
            self.assertEqual(plan["intent"]["action"], "run_call")
            self.assertEqual(plan["intent"]["data"]["argv"][1], "-u")
            if expected == "denied":
                await self.rpc(b, "cancel", id=fid)
            else:
                write(b.root / "etc/kovan/araclar.json", {"surum": 1, "araclar": []})
                signal.raise_signal(signal.SIGHUP)
                await until(lambda: one(a, "SELECT 1 FROM catalogs WHERE dir='in' AND tools=?", b"[]"))
            await until(lambda: one(a, "SELECT 1 FROM calls WHERE id=? AND state='completed'", fid))
            item = (await self.rpc(a, "read"))["items"][-1]
            self.assertEqual(item["content"]["result"]["status"], expected)
        self.assertEqual((await self.rpc(b, "auto.status"))["used"], 0)

    async def test_reload_transport_and_events(self):
        a, b = self.a, self.b
        count = len(self.sessions)
        self.config[b.root]["dinle"]["port"] = 8766 if b.cfg.raw["dinle"]["port"] != 8766 else 8767
        self.config[b.root]["otomatik"]["konu_tur_siniri"] = 0
        await self.reload_b()
        await until(lambda: len(self.sessions) > count and b.connected)
        with patch.object(ipc, "SOCKET", b.root / "run/kovan.sock"):
            async with ipc.watch(None) as events:
                mid = await self.message(a)
                event = await asyncio.wait_for(anext(events), 3)
                self.assertEqual((event.kind, event.item_id), ("message", mid))
            async with ipc.watch(event.cursor) as events:
                job = await asyncio.wait_for(anext(events), 3)
                self.assertEqual((job.kind, job.item_id), ("job", mid))
        for _ in range(2):
            await self.rpc(b, "draft.msg", baslik="Konu", metin="yanıt", yanit=mid, otomatik=True)
        self.assertFalse(one(b, "SELECT 1 FROM events WHERE kind='limit'"))
