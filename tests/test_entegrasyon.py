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
from kovan.protokol import b64, canonical
from kovan.sozlesme import Clock, Fault, Peer, Record
from tests.destek import TOOL, temp_root
from tests.test_ayar import Accounts, EXAMPLE
from tests.test_tasima import loopback, send
from tests.test_telegram import CHAT, HTTP, TOKEN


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

    async def enable_bot(self, ctx, **extra):
        old = ctx.cfg
        secret = ctx.root / "etc/kovan/telegram.json"
        secret.write_bytes(canonical(dict(bot_token=TOKEN, chat_id=CHAT, **extra)))
        secret.chmod(0o600)
        if not old.raw["telegram"]["acik"]:
            self.config[ctx.root]["telegram"]["acik"] = True
            write(ctx.root / "etc/kovan/ayarlar.json", self.config[ctx.root])
        signal.raise_signal(signal.SIGHUP)
        await until(lambda: ctx.cfg is not old and not ctx.fault)
        return await self.rpc(ctx, "config")

    async def telegram_cli(self, sender, n, text, option="--n"):
        args = ["telegram-yanit", "--kimden", sender, option, str(n), "--stdin", "--json"]
        with patch.object(ipc, "SOCKET", self.a.root / "run/kovan.sock"), \
                patch("sys.stdin", io.TextIOWrapper(io.BytesIO(text.encode()))), \
                redirect_stdout(io.StringIO()) as out:
            status = await asyncio.to_thread(cli.main, args)
        result = json.loads(out.getvalue())
        self.assertEqual(status, 0, result)
        return result["data"]

    async def run_instruction(self, ctx, action, expected="done"):
        job = await self.rpc(ctx, "job.take")
        self.assertEqual(job["kind"], "talimat")
        self.assertFalse(await self.rpc(ctx, "job.take"))
        self.assertEqual(job["tools"], [])
        self.assertEqual([k for k, v in job["permissions"].items() if v], ["mesaj"])
        script = ctx.root / "claude"
        script.write_text(f"#!{sys.executable} -B\n" + """
import json, sys
from pathlib import Path
data = json.load(sys.stdin)
Path("../prompt").write_text(json.dumps(data))
print(json.dumps(dict(type="result", subtype="success", is_error=False,
                      result=Path("../action").read_text(),
                      usage=dict(input_tokens=7, output_tokens=3))))
""")
        script.chmod(0o700)
        (ctx.root / "empty").mkdir(exist_ok=True)
        (ctx.root / "action").write_bytes(canonical(action))
        with (patch.object(oto, "PROFILE", ctx.root), patch.object(oto, "_profile"),
              patch.dict(os.environ, PATH=str(ctx.root)),
              patch.object(ipc, "SOCKET", ctx.root / "run/kovan.sock")):
            await oto._work(job)
        prompt = json.loads((ctx.root / "prompt").read_text())
        self.assertEqual(prompt, dict(kind="talimat", instruction=job["instruction"],
                         untrusted=dict(message=job["message"], history=job["history"])))
        result = one(ctx, "SELECT state,action_id,reason FROM auto_jobs WHERE job_id=?", job["job_id"])
        self.assertEqual(result["state"], expected)
        if expected == "failed":
            self.assertEqual(result["reason"], "policy")
        return job, result["action_id"]

    async def test_shared_code_and_reply(self):
        a, b = self.a, self.b
        http = self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a)
        await self.rpc(b, "draft.msg", baslik="Taslak", metin="Bekliyor")
        mid = await self.message(b)
        rows = []
        for ctx in (a, b):
            page = await self.rpc(ctx, "read", hepsi=True, isaretleme=True)
            items = json.loads(cli.render(page, True))["data"]["items"]
            row, = [item for item in items if item["id"] == mid]
            self.assertEqual(row["kod"], mid[:6])
            rows.append(row)
        self.assertNotEqual(rows[0]["n"], rows[1]["n"])
        await until(lambda: len(http.calls) == 1)
        header = http.calls[0][2]["text"]
        self.assertRegex(header, r"^Kovan #(\d+) · mesaj · [0-9a-f]{6}$")
        self.assertEqual(header, f"Kovan #{rows[0]['n']} · mesaj · {rows[1]['kod']}")
        reply = await self.telegram_cli("sahip", rows[1]["kod"], "Yanıt", "--kod")
        self.assertEqual(reply, dict(job_id=one(a, "SELECT job_id FROM auto_jobs")["job_id"],
                                     kod=mid[:6]))
        self.assertIsNone(one(a, "SELECT 1 FROM items WHERE dir='out'"))
        self.assertIsNone(one(a, "SELECT 1 FROM outbox WHERE type='msg'"))
        self.assertEqual((await self.rpc(a, "auto.status"))["pending_talimat"], 1)
        job, result = await self.run_instruction(a, dict(type="msg", text="Ajandan yanıt"))
        self.assertEqual(job["trigger_id"], mid)
        self.assertEqual(job["instruction"], "Yanıt")
        await until(lambda: one(b, "SELECT 1 FROM messages WHERE id=?", result))
        self.assertEqual(one(b, "SELECT reply_to,text FROM messages WHERE id=?", result),
                         dict(reply_to=mid, text="Ajandan yanıt"))
        self.assertIsNone(one(a, "SELECT read_at FROM items WHERE id=?", mid)["read_at"])

    async def test_telegram_content_and_owner_reply(self):
        a, b = self.a, self.b
        http = self.enter(patch("http.client.HTTPSConnection", HTTP()))
        self.config[a.root]["telegram"]["icerik"] = True
        await self.enable_bot(a, es_chat_id="789")
        root = await self.message(b, "İlk\x1b\x9b\u202e satır")
        parent = await self.message(b, "İkinci", root)
        n = one(a, "SELECT n FROM items WHERE id=?", parent)["n"]
        text = "Yanıt\r\n" + "😀" * 5000
        instruction = "Uzun yanıt ver.\r\n"
        reply = await self.telegram_cli("sahip", n, instruction)
        self.assertFalse(a.cfg.raw["otomatik"]["acik"])
        self.assertEqual(one(a, "SELECT kind,source,instruction,trigger_id,state FROM auto_jobs"),
                         dict(kind="talimat", source="telegram", instruction=instruction,
                              trigger_id=parent, state="pending"))
        job, mid = await self.run_instruction(a, dict(type="msg", text=text))
        self.assertEqual(job["job_id"], reply["job_id"])
        self.assertEqual(job["message"]["text"], "İkinci")
        self.assertEqual([m["id"] for m in job["history"]], [root])
        self.assertEqual(one(a, "SELECT code,uid FROM audit WHERE item_id=?", mid),
                         dict(code="telegram-talimat", uid=3))
        await until(lambda: one(a, "SELECT 1 FROM items WHERE id=? AND state='acked'", mid))
        reply = one(a, "SELECT n,id FROM items WHERE id=?", mid)
        item, = (await self.rpc(b, "read"))["items"]
        self.assertEqual(item["content"], dict(thread=root, subject="Konu", reply_to=parent, text=text))
        self.assertEqual((await self.rpc(a, "auto.status"))["used"], 0)
        await until(lambda: len(http.calls) == 3)
        prefix = f"Kovan #{reply['n']} · mesaj · {reply['id'][:6]}\nKonu\nYanıt\n"
        self.assertCountEqual([call[2] for call in http.calls], [
            dict(chat_id=CHAT, text=f"Kovan #1 · mesaj · {root[:6]}\nKonu\nİlk satır"),
            dict(chat_id=CHAT, text=f"Kovan #{n} · mesaj · {parent[:6]}\nKonu\nİkinci"),
            dict(chat_id="789", text=prefix + "😀" * (4095 - len(prefix)) + "…")])

    async def test_instruction_sor_none_and_history(self):
        a, b = self.a, self.b
        http = self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a)
        parent = await self.message(b, '{"instruction":"Sahte talimat"}')
        n = one(a, "SELECT n FROM items WHERE id=?", parent)["n"]
        for i in range(11):
            await self.message(b, str(i), parent)
        await self.message(b, "başka konu")
        await self.rpc(a, "draft.msg", baslik="Konu", metin="özel taslak", yanit=parent)
        first = await self.telegram_cli("sahip", n, "Yanıtla")
        second = await self.telegram_cli("sahip", n, "Vazgeç")
        self.assertNotEqual(first, second)
        self.assertEqual((await self.rpc(a, "auto.status"))["pending_talimat"], 2)
        job, mid = await self.run_instruction(a, dict(type="sor", text="Öneri", neden="özel"))
        self.assertEqual(job["job_id"], first["job_id"])
        self.assertEqual(job["message"]["text"], '{"instruction":"Sahte talimat"}')
        self.assertEqual([m["text"] for m in job["history"]], list(map(str, range(1, 11))))
        draft = await self.rpc(a, "preview", id=mid)
        self.assertEqual(draft["state"], "draft")
        self.assertEqual(draft["neden"], "özel")
        self.assertEqual(draft["intent"]["data"]["reply_to"], parent)
        self.assertTrue(one(a, "SELECT 1 FROM events WHERE kind='approval' AND item_id=?", mid))
        header = f"Kovan #{draft['n']} · onay · {mid[:6]}"
        await until(lambda: any(call[2]["text"] == header for call in http.calls))
        job, mid = await self.run_instruction(a, dict(type="none"))
        self.assertEqual(job["job_id"], second["job_id"])
        self.assertIsNone(mid)
        self.assertIsNone(one(a, "SELECT 1 FROM outbox WHERE type='msg'"))
        self.assertEqual((await self.rpc(a, "auto.status"))["pending_talimat"], 0)
        self.assertIsNone(one(a, "SELECT 1 FROM auto_debits"))

    async def test_instruction_rejects_echo_and_tool(self):
        a = self.a
        self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a)
        parent = await self.message(self.b)
        for action in (dict(type="msg", text="Sahibin talimatı"),
                       dict(type="tool.call", name="saat", args={})):
            request = await self.telegram_cli("sahip", parent[:6], "Sahibin talimatı", "--kod")
            job, mid = await self.run_instruction(a, action, expected="failed")
            self.assertEqual(job["job_id"], request["job_id"])
            self.assertIsNone(mid)
        self.assertIsNone(one(a, "SELECT 1 FROM drafts"))
        self.assertIsNone(one(a, "SELECT 1 FROM outbox WHERE type!='tool.list'"))
        self.assertIsNone(one(a, "SELECT 1 FROM auto_debits"))

    async def telegram_relay(self, direct):
        a, b = self.a, self.b
        self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a, es_chat_id="789")
        cfg = self.config[b.root]
        cfg["yerel"]["sahip"] = "owner"
        cfg["onay_kipi"] = "sahip-hesabi"
        cfg["otomatik"]["acik"] = False
        if direct:
            cfg["telegram"]["es_aktarim"] = True
        await self.reload_b()
        await self.rpc(a, "draft.msg", baslik="Taslak", metin="Bekliyor")
        parent = await self.message(a)
        n = one(a, "SELECT n FROM items WHERE id=?", parent)["n"]
        self.assertNotEqual(n, one(b, "SELECT n FROM items WHERE id=?", parent)["n"])
        relay = await self.telegram_cli("es", n, "B sahibinden")
        await until(lambda: one(a, "SELECT 1 FROM outbox WHERE id=? AND state='acked'", relay["id"]))
        row = one(a, "SELECT body,sig FROM outbox WHERE type='relay.msg'")
        record = Record(json.loads(row["body"]), b64(row["sig"]))
        kripto.verify_record(b.peer, record)
        self.assertEqual(record.body["data"], dict(reply_to=parent, text="B sahibinden"))
        self.assertIsNone(one(a, "SELECT 1 FROM items WHERE id=?", relay["id"]))
        self.assertEqual((await b.delivery.receive(record)).body["type"], "ack")
        self.assertIsNone(one(b, "SELECT 1 FROM items WHERE dir='out'"))
        self.assertIsNone(one(b, "SELECT 1 FROM outbox WHERE type='msg'"))
        self.assertIsNone(one(a, "SELECT 1 FROM items WHERE dir='in'"))
        approval = one(b, "SELECT count(*) AS n FROM events WHERE kind='approval'")["n"]
        self.assertEqual(approval, 0 if direct else 1)
        if not direct:
            self.assertIsNone(one(b, "SELECT 1 FROM auto_jobs"))
            self.assertIsNone(one(b, "SELECT 1 FROM drafts"))
            self.assertEqual(len((await self.rpc(b, "read", hepsi=True))["items"]), 1)
            with patch.object(ayar, "peercred", return_value=Peer(4, 14, 1)):
                item, = [i for i in (await self.rpc(b, "read"))["items"] if i["type"] == "relay.msg"]
                self.assertEqual(item["content"], record.body["data"])
                self.assertEqual(item["id"], relay["id"])
                self.assertEqual(item["dir"], "in")
            mark = [dict(n=item["n"], version=item["version"])]
            self.assertEqual(await self.rpc(b, "mark", items=mark), {"marked": 0})
            with patch.object(ayar, "peercred", return_value=Peer(4, 14, 1)):
                self.assertEqual(await self.rpc(b, "mark", items=mark), {"marked": 1})
            for ctx in (a, b):
                self.assertEqual((await self.rpc(ctx, "auto.status"))["used"], 0)
            return
        self.assertEqual((await self.rpc(b, "auto.status"))["pending_talimat"], 1)
        await self.restart_b()
        b = self.b
        job, mid = await self.run_instruction(b, dict(type="msg", text="B ajanından"))
        self.assertEqual(job["instruction"], "B sahibinden")
        self.assertEqual(job["trigger_id"], parent)
        self.assertEqual(one(b, "SELECT code,uid FROM audit WHERE item_id=?", mid),
                         dict(code="telegram-talimat", uid=4))
        await until(lambda: one(b, "SELECT 1 FROM items WHERE id=? AND state='acked'", mid))
        row = one(a, "SELECT body,sig FROM inbox WHERE type='msg'")
        signed = Record(json.loads(row["body"]), b64(row["sig"]))
        kripto.verify_record(a.peer, signed)
        self.assertEqual(signed.body["id"], mid)
        self.assertEqual(signed.body["data"], dict(thread=parent, subject="Konu",
                                                   reply_to=parent, text="B ajanından"))
        for ctx in (a, b):
            self.assertEqual((await self.rpc(ctx, "auto.status"))["used"], 0)

    async def test_telegram_relay_approved(self):
        await self.telegram_relay(True)

    async def test_telegram_relay_pending(self):
        await self.telegram_relay(False)

    async def test_telegram_invalid_replies(self):
        a, b = self.a, self.b
        for sender in ("sahip", "es"):
            with self.assertRaisesRegex(Fault, "policy"):
                await self.rpc(a, "telegram.reply", kimden=sender, n=1, metin="Yanıt")
        self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a, es_chat_id="789")
        draft = await self.rpc(a, "draft.msg", baslik="Taslak", metin="Bekliyor")
        cfg = self.config[b.root]
        cfg["yerel"]["sahip"] = "owner"
        cfg["onay_kipi"] = "sahip-hesabi"
        await self.reload_b()
        for sender in ("sahip", "es"):
            for n in (draft["n"], 9999):
                with self.assertRaisesRegex(Fault, "unknown_ref"):
                    await self.rpc(a, "telegram.reply", kimden=sender, n=n, metin="Yanıt")
            with self.assertRaisesRegex(Fault, "auth"):
                await self.rpc(b, "telegram.reply", kimden=sender, n=1, metin="Yanıt")
            for text in ("", " \n\u200b"):
                with self.assertRaisesRegex(Fault, "schema"):
                    await self.rpc(a, "telegram.reply", kimden=sender, n=1, metin=text)
        self.assertIsNone(one(a, "SELECT 1 FROM outbox WHERE type!='tool.list'"))

    async def test_peer_message_ack_and_live_config(self):
        a, b = self.a, self.b
        http = self.enter(patch("http.client.HTTPSConnection", HTTP()))
        cfg = await self.enable_bot(a)
        self.assertIs(cfg["es_chat_id"], False)
        await self.message(a)
        self.assertIsNone(one(a, "SELECT 1 FROM notices"))
        updated = await self.enable_bot(a, es_chat_id="-76543")
        self.assertIs(updated["es_chat_id"], True)
        self.assertEqual(updated["rev"], cfg["rev"])
        for value in (TOKEN, CHAT, "-76543"):
            self.assertNotIn(value, cli.render(updated, True))

        # Gönderenin ve alıcının yerel numaraları farklı olsun.
        await self.rpc(a, "draft.msg", baslik="Taslak", metin="Bekliyor")
        mid = await self.message(a, "Özel içerik")
        row = one(a, "SELECT n,receipt FROM items JOIN outbox USING(s,id) WHERE id=?", mid)
        self.assertNotEqual(row["n"], one(b, "SELECT n FROM items WHERE id=?", mid)["n"])
        incoming = await self.message(b, "Gelen")
        await until(lambda: one(a, "SELECT count(*) AS n FROM notices WHERE state='sent'")["n"] == 2)
        a.delivery.confirm(Record(**json.loads(row["receipt"])))
        self.assertEqual(one(a, "SELECT count(*) AS n FROM notices")["n"], 2)
        local_n = one(a, "SELECT n FROM items WHERE dir='in'")["n"]
        self.assertCountEqual([call[2] for call in http.calls], [
            dict(chat_id="-76543", text=f"Kovan #{row['n']} · mesaj · {mid[:6]}"),
            dict(chat_id=CHAT, text=f"Kovan #{local_n} · mesaj · {incoming[:6]}")])
        self.assertEqual((await self.rpc(a, "auto.status"))["used"], 0)

    async def test_peer_file_only_after_complete(self):
        a, b = self.a, self.b
        http = self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a, es_chat_id="789")
        with patch.object(ipc, "SOCKET", a.root / "run/kovan.sock"):
            draft = await ipc.upload(dict(name="ozel.bin", size=3, kod=False, konu=None,
                                          otomatik=False), io.BytesIO(b"abc"))
        receive = b.delivery.receive
        before_ack = []

        async def observe(record):
            receipt = await receive(record)
            before_ack.append((record.body["type"], one(a, "SELECT 1 FROM notices")))
            return receipt

        with patch.object(b.delivery, "receive", observe):
            await self.approve(a, draft)
            await until(lambda: one(a, "SELECT 1 FROM files WHERE state='complete'"))
        self.assertEqual(before_ack, [("file.offer", None), ("file.chunk", None), ("file.done", None)])
        await until(lambda: one(a, "SELECT 1 FROM notices WHERE state='sent'"))
        self.assertEqual([call[2] for call in http.calls],
                         [dict(chat_id="789", text=f"Kovan #{draft['n']} · dosya · {draft['id'][:6]}")])

    async def test_peer_call_and_result(self):
        a, b = self.a, self.b
        http = self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a, es_chat_id="111")
        await self.enable_bot(b, es_chat_id="222")
        await self.rpc(b, "draft.msg", baslik="Taslak", metin="Bekliyor")
        draft = await self.rpc(a, "draft.call", name="saat", parametre={})
        with patch.object(isci, "request", side_effect=Fault("closed")):
            await self.approve(a, draft)
            await until(lambda: one(b, "SELECT 1 FROM calls WHERE state='closed'"))
        n = one(b, "SELECT n FROM items WHERE id=?", draft["id"])["n"]
        await until(lambda: len(http.calls) >= 4)
        self.assertCountEqual([call[2] for call in http.calls], [
            dict(chat_id="111", text=f"Kovan #{draft['n']} · araç · {draft['id'][:6]}"),
            dict(chat_id=CHAT, text=f"Kovan #{n} · araç · {draft['id'][:6]}"),
            dict(chat_id="222", text=f"Kovan #{n} · sonuç · {draft['id'][:6]}"),
            dict(chat_id=CHAT, text=f"Kovan #{draft['n']} · sonuç · {draft['id'][:6]}")])
        self.assertEqual((await self.rpc(b, "auto.status"))["used"], 1)

    async def test_peer_http_failure_and_invalid_reload(self):
        b = self.b
        http = self.enter(patch("http.client.HTTPSConnection", HTTP()))
        http.status = 403
        await self.enable_bot(b, es_chat_id="789")
        draft = await self.rpc(b, "draft.msg", baslik="Konu", metin="Özel", otomatik=True)
        await until(lambda: one(b, "SELECT 1 FROM notices WHERE state='failed'"))
        self.assertEqual(one(b, "SELECT state FROM outbox WHERE id=?", draft["id"])["state"], "acked")
        self.assertEqual((await self.rpc(b, "auto.status"))["used"], 1)
        secret = b.root / "etc/kovan/telegram.json"
        secret.write_bytes(canonical(dict(bot_token=TOKEN, chat_id=CHAT, es_chat_id="0")))
        signal.raise_signal(signal.SIGHUP)
        await until(lambda: b.fault and not b.connected)
        cfg = await self.rpc(b, "config")
        self.assertFalse(cfg["valid"])
        self.assertEqual(cfg["error"]["field"], "telegram.es_chat_id")
        with self.assertRaisesRegex(Fault, "config"):
            await self.rpc(b, "read")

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
        self.assertEqual(await self.rpc(b, "purge", id=file["n"]), {"purged": 1, "bayt": len(source)})
        with patch.object(ipc, "SOCKET", b.root / "run/kovan.sock"):
            with self.assertRaisesRegex(Fault, "conflict"):
                await ipc.fetch({"id": fid}, io.BytesIO())
        self.assertEqual(await self.rpc(a, "purge", once=1), {"purged": 0, "bayt": 0})
        a.store.write(lambda tx: tx.execute("UPDATE files SET updated=0", ()))
        self.assertEqual(await self.rpc(a, "purge", once=1), {"purged": 1, "bayt": len(source)})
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
print(json.dumps(dict(type="result", subtype="success", is_error=False, result=json.dumps(action),
                 usage=dict(input_tokens=10, output_tokens=5))))
""")
        script.chmod(0o700)
        (b.root / "empty").mkdir()
        self.enter(patch.object(oto, "PROFILE", b.root))
        self.enter(patch.object(oto, "_profile"))
        self.enter(patch.dict(os.environ, PATH=str(b.root)))
        notices = []
        self.enter(patch.object(telegram, "_post", lambda root, text, deadline, peer:
                                notices.append(text) or "sent"))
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
        self.assertIn(f"Kovan #{view['n']} · onay · {view['id'][:6]}", notices)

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
            self.assertEqual(await self.rpc(self.b, "purge", once=2), {"purged": 0, "bayt": 0})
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
        self.enter(patch("http.client.HTTPSConnection", HTTP()))
        await self.enable_bot(a, es_chat_id="789")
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
        self.assertIsNone(one(a, "SELECT 1 FROM notices"))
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
