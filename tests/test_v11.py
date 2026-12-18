"""v1.1 yerel özellikleri iki gerçek kovand, IPC ve şifreli WS oturumuyla.

Tüm veri geçici dizinlerdedir. Canlı kurulum, servis veya gerçek veri kullanılmaz.
"""

import asyncio
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from kovan import cli, gorunum, ipc, oto, telegram, uygulama
from kovan.protokol import canonical
from kovan.sozlesme import Fault
from tests import test_entegrasyon as E
from tests.test_entegrasyon import one, until

FUTURE = "2099-01-01T00:00:00Z"


class V11(unittest.IsolatedAsyncioTestCase):
    async def cli(self, ctx, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(ipc, "SOCKET", ctx.root / "run/kovan.sock"), \
                redirect_stdout(out), redirect_stderr(err):
            code = await asyncio.to_thread(cli.main, [*args, "--json"])
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        return code, lines, err.getvalue()

    async def send_file(self, ctx, data, name="veri.bin"):
        path = ctx.root / name
        path.write_bytes(data)
        with patch.object(ipc, "SOCKET", ctx.root / "run/kovan.sock"), path.open("rb") as source:
            draft = await ipc.upload(dict(name=name, size=len(data), kod=False, konu=None,
                                          otomatik=False), source)
        await self.approve(ctx, draft)
        await until(lambda: one(ctx, "SELECT state FROM files WHERE id=?", draft["id"])["state"]
                    in ("complete", "purged"))
        return draft

    def read_at(self, ctx):
        return ctx.store.write(lambda tx: tx.all("SELECT n,read_at FROM items ORDER BY n", ()))


for _name in ("asyncSetUp", "start", "ready", "shutdown", "restart_b", "rpc", "approve",
              "message", "enable_bot", "reload_b"):
    setattr(V11, _name, getattr(E.Pair, _name))


class Listen(V11):
    async def test_cursor_filters_fields_and_status(self):
        a, b = self.a, self.b
        start = (await self.rpc(a, "status"))["imlec"]
        mid = await self.message(b, "dinle")
        status = await self.rpc(a, "status")
        self.assertGreater(status["imlec"], start)
        code, lines, err = await self.cli(a, "dinle", "--imlec", str(start), "--bir",
                                          "--tur", "message", "--tur", "message", "--yon", "in")
        self.assertEqual((code, err), (0, ""))
        event = lines[0]["data"]
        n = one(a, "SELECT n FROM items WHERE id=?", mid)["n"]
        self.assertEqual((event["kind"], event["item_id"], event["n"], event["kod"], event["dir"]),
                         ("message", mid, n, mid[:6], "in"))
        # Yön filtresi öğesiz olayları ve diğer yönü atlar.
        code, lines, _ = await self.cli(b, "dinle", "--imlec", "0", "--bir", "--yon", "out")
        self.assertEqual(lines[0]["data"]["dir"], "out")
        # Eski --sonra aynı olay imlecini kullanır ve uyarı verir. stdout JSON kalır.
        code, lines, err = await self.cli(a, "dinle", "--sonra", str(start), "--bir",
                                          "--tur", "message")
        self.assertEqual(code, 0)
        self.assertIn("--imlec", err)
        self.assertEqual(lines[0]["data"]["item_id"], mid)
        code, _, _ = await self.cli(a, "dinle", "--sonra", "1", "--imlec", "1")
        self.assertEqual(code, 2)
        self.assertEqual(await self.cli(a, "dinle", "--tur", "yok"), (2, [{
            "v": 1, "ok": False, "error": {"code": "usage", "field": None}}], ""))

    def test_owner_only_records_stay_filtered(self):
        relay = dict(cursor=5, kind="approval", item_id="x", created=0, item_n=3,
                     item_dir="in", item_type="relay.msg")
        message = dict(relay, item_type="msg")
        bare = dict(relay, item_id=None, item_n=None, item_dir=None, item_type=None)
        self.assertFalse(ipc._visible(relay, False, set(), None))
        self.assertTrue(ipc._visible(relay, True, set(), None))
        self.assertTrue(ipc._visible(message, False, {"approval"}, "in"))
        self.assertFalse(ipc._visible(message, False, {"message"}, None))
        self.assertFalse(ipc._visible(bare, True, set(), "in"))
        self.assertEqual(ipc._event_view(message), dict(cursor=5, kind="approval", item_id="x",
                                                        created=0, n=3, dir="in"))
        self.assertEqual(ipc._event_view(bare), dict(cursor=5, kind="approval", item_id=None,
                                                     created=0))


class Threads(V11):
    async def test_older_draft_sent_after_incoming(self):
        a, b = self.a, self.b
        root = await self.message(b)
        draft = await self.rpc(a, "draft.msg", baslik="Konu", metin="taslak", yanit=root)
        await self.message(b, "yeni", root)
        await self.approve(a, draft)
        self.assertEqual((await self.rpc(a, "threads"))["items"][0]["son_yazan"], "biz")
        self.assertEqual((await self.rpc(a, "agenda"))["karsidan"][0]["id"], draft["id"])


    async def test_threads_agenda_are_read_only(self):
        a, b = self.a, self.b
        root = await self.message(b, "Soru?")
        before = self.read_at(a)
        listing = await self.rpc(a, "threads")
        row, = listing["items"]
        self.assertEqual((row["id"], row["okunmamis"], row["son_yazan"], row["mesaj"]),
                         (root, 1, "karsi", 1))
        self.assertEqual((await self.rpc(b, "threads"))["items"][0]["son_yazan"], "biz")
        self.assertEqual(await self.rpc(a, "agenda", kisa=True),
                         dict(bizden_beklenen=1, karsidan_beklenen=0))
        full = await self.rpc(a, "agenda")
        self.assertEqual([i["id"] for i in full["bizden"]], [root])
        self.assertEqual(await self.rpc(b, "agenda", kisa=True),
                         dict(bizden_beklenen=0, karsidan_beklenen=1))
        code, lines, _ = await self.cli(a, "gundem", "--kisa")
        self.assertEqual(lines[0]["data"], dict(bizden_beklenen=1, karsidan_beklenen=0))
        self.assertNotIn("Soru", json.dumps(lines))
        code, lines, _ = await self.cli(a, "konu", "liste")
        self.assertEqual(lines[0]["data"]["items"][0]["kod"], root[:6])
        self.assertEqual(self.read_at(a), before, "görünümler okundu işareti koymaz")
        await self.message(a, "Yanıt", root)
        self.assertEqual(await self.rpc(a, "agenda", kisa=True),
                         dict(bizden_beklenen=0, karsidan_beklenen=1))
        # Gönderilmemiş taslak beklentiyi değiştirmez.
        await self.rpc(b, "draft.msg", baslik="Konu", metin="taslak", yanit=root)
        self.assertEqual(await self.rpc(b, "agenda", kisa=True),
                         dict(bizden_beklenen=1, karsidan_beklenen=0))

    async def test_export_markdown_neutralised_verified_0600(self):
        a, b = self.a, self.b
        attack = ("````\n# Başlık\n<script>alert(1)</script> [tık](http://e.example) "
                  "\x1b]0;x\x07 \u202egizli\u2028son\\n")
        root = await self.message(b, attack)
        await self.message(a, "Normal yanıt", root)
        before = self.read_at(a)
        target = a.root / "aktarim.md"
        code, lines, _ = await self.cli(a, "konu", "disa-aktar", root, str(target))
        self.assertEqual(code, 0, lines)
        summary = lines[0]["data"]
        self.assertEqual((summary["mesaj"], summary["imza"]), (2, {"dogrulandi": 2}))
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        text = target.read_text()
        self.assertTrue(text.rstrip().endswith("> " + gorunum.EXPORT_NOTE))
        self.assertEqual(text.count(gorunum.EXPORT_NOTE), 2)
        for raw in ("\x1b", "\x07", "\u202e", "\u2028"):
            self.assertNotIn(raw, text)
        self.assertIn("\\x1b", text)
        self.assertIn("\\u202e", text)
        self.assertIn("`````text\n````", text, "çit içerikteki en uzun diziden uzun")
        outside, fence = [], None
        for line in text.splitlines():
            if fence is None and line.startswith("```"):
                fence = line[:len(line) - len("text")]
            elif fence is not None and line == fence:
                fence = None
            elif fence is None:
                outside.append(line)
        self.assertIsNone(fence)
        # Kod bloğu dışındaki her satır güvenilir alanlardan üretilmiştir.
        for word in ("script", "Başlık", "tık", "e.example", "gizli"):
            self.assertNotIn(word, "\n".join(outside))
        self.assertEqual(self.read_at(a), before)
        code, lines, _ = await self.cli(a, "konu", "disa-aktar", root, str(target))
        self.assertEqual((code, lines[0]["error"]["code"]), (5, "conflict"))
        # DB metni imzalı gövdeyle uyuşmazsa dışa aktarım bunu açıkça gösterir.
        a.store.write(lambda tx: tx.execute("UPDATE messages SET text='değişti' WHERE id=?",
                                            (root,)))
        page = await self.rpc(a, "export", konu=root)
        self.assertEqual([i["imza"] for i in page["items"]], ["uyusmazlik", "dogrulandi"])

    async def test_export_requires_owner(self):
        cfg = self.config[self.b.root]
        cfg["yerel"]["sahip"] = "owner"
        cfg["onay_kipi"] = "sahip-hesabi"
        await self.reload_b()
        root = await self.message(self.a)
        for op, args in (("export", dict(konu=root)), ("auto.unhalt", {}),
                         ("decision.set", dict(id=root, durum="accepted"))):
            with self.assertRaisesRegex(Fault, "auth"):
                await self.rpc(self.b, op, **args)


class Trace(V11):
    async def test_message_trace_and_collision(self):
        a, b = self.a, self.b
        mid = await self.message(b, "izle")
        view = await self.rpc(b, "trace", kod=mid[:6])
        self.assertEqual(view["yerel_onay"]["kaynak"], "approved")
        self.assertEqual(view["kuyruk"]["state"], "acked")
        self.assertEqual(view["makbuz"]["tur"], "ack")
        self.assertIsNotNone(view["son_deneme"])
        incoming = await self.rpc(a, "trace", id=mid)
        self.assertEqual(incoming["alim"]["outcome"], "accepted")
        self.assertEqual(incoming["alim"]["makbuz"]["tur"], "ack")
        code, lines, _ = await self.cli(b, "teslim", "--kod", mid[:6])
        self.assertEqual((code, lines[0]["data"]["kod"]), (0, mid[:6]))
        twin = mid[:6] + ("0" if mid[6] != "0" else "1") + mid[7:]
        a.store.write(lambda tx: tx.execute(
            """INSERT INTO items(s,id,dir,type,state,thread,created,origin)
               VALUES(?,?,'in','msg','accepted',?,0,'peer')""", (a.delivery.s, twin, mid)))
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.rpc(a, "trace", kod=mid[:6])
        code, lines, _ = await self.cli(a, "teslim", "--kod", mid[:6])
        self.assertEqual(code, 5)
        with self.assertRaisesRegex(Fault, "not_found"):
            await self.rpc(a, "trace", kod="ffffff" if mid[:6] != "ffffff" else "eeeeee")

    async def test_tool_result_trace(self):
        a, b = self.a, self.b
        draft = await self.rpc(a, "draft.call", name="saat", parametre={})
        await self.approve(a, draft)
        await until(lambda: one(a, "SELECT state FROM calls WHERE id=?", draft["id"])["state"]
                    == "completed")
        view = await self.rpc(a, "trace", id=draft["n"])
        # İşçi soketi bu testte yok. Sonuç durumu yine izlenir, çıktı içeriği gösterilmez.
        self.assertEqual((view["arac_sonucu"]["status"], view["arac_sonucu"]["exit"]),
                         ("interrupted", None))
        self.assertNotIn("stdout", view["arac_sonucu"])
        await until(lambda: one(b, "SELECT state FROM outbox WHERE type='tool.result'")["state"]
                    == "acked")
        served = await self.rpc(b, "trace", id=draft["id"])
        self.assertEqual(served["yerel_onay"]["kaynak"], "auto")
        self.assertEqual(served["arac_sonucu"]["teslim"]["makbuz"]["tur"], "ack")


class Permissions(V11):
    async def test_tool_only_runner(self):
        perms = self.config[self.b.root]["otomatik"]["izinler"]
        perms.update(mesaj=False, arac_cagir=True, dosya=False)
        await self.reload_b()
        view = await self.rpc(self.b, "permissions")
        self.assertTrue(next(p for p in view["yollar"] if p["yol"] == "otomatik_yanit")["acik"])


    async def test_permissions_view_lists_paths_that_send_while_off(self):
        a, b = self.a, self.b
        view = await self.rpc(a, "permissions")
        self.assertFalse(view["otomasyon"]["acik"])
        self.assertEqual(view["otomasyon_kapaliyken_gonderebilen"],
                         ["sahip_onayi", "gelen_cagri_reddi", "sistem_kayitlari"])
        self.assertEqual(view["kasa"], dict(yol=None, erisim="kapalı"))
        self.assertEqual(view["gunluk_butce"]["limit"], 3)
        paths = {p["yol"]: p for p in view["yollar"]}
        self.assertFalse(paths["otomatik_yanit"]["acik"])
        await self.enable_bot(a)
        view = await self.rpc(a, "permissions")
        self.assertIn("telegram_sahip_talimati", view["otomasyon_kapaliyken_gonderebilen"])
        self.assertIn("telegram_es_aktarimi", view["otomasyon_kapaliyken_gonderebilen"])
        self.assertTrue(view["telegram"]["talimat_yolu"])
        other = await self.rpc(b, "permissions")
        self.assertTrue(other["otomasyon"]["etkin"])
        self.assertTrue({p["yol"]: p for p in other["yollar"]}["otomatik_yanit"]["acik"])
        self.assertNotIn("telegram_es_aktarimi", other["otomasyon_kapaliyken_gonderebilen"])
        self.assertNotIn("bot_token", json.dumps(view))
        code, lines, _ = await self.cli(a, "izinler")
        self.assertEqual(code, 0)


class Decisions(V11):
    async def test_local_decisions_grant_no_authority(self):
        a, b = self.a, self.b
        decision = await self.message(b, "KARAR: Cuma 14:00 toplantı\nAyrıntılar burada")
        plain = await self.message(b, "Bu bir karar değil")
        listing = await self.rpc(a, "decisions")
        row, = listing["items"]
        self.assertEqual((row["id"], row["durum"], row["baslik"]),
                         (decision, "open", "KARAR: Cuma 14:00 toplantı"))
        self.assertEqual(listing["not"], gorunum.DECISION_NOTE)
        tx_next = one(a, "SELECT tx_next FROM streams")["tx_next"]
        code, lines, _ = await self.cli(a, "karar", "isaretle", decision, "accepted")
        self.assertEqual((code, lines[0]["data"]["durum"]), (0, "accepted"))
        self.assertEqual(one(a, "SELECT tx_next FROM streams")["tx_next"], tx_next,
                         "karar durumu gönderim yapmaz")
        self.assertFalse((await self.rpc(a, "decisions", durum="open"))["items"])
        self.assertEqual(len((await self.rpc(a, "decisions", durum="accepted"))["items"]), 1)
        with self.assertRaisesRegex(Fault, "unknown_ref"):
            await self.rpc(a, "decision.set", id=plain, durum="rejected")
        with self.assertRaisesRegex(Fault, "schema"):
            await self.rpc(a, "decision.set", id=decision, durum="onaylandi")
        self.assertEqual(one(a, "SELECT code FROM audit WHERE action='decision'")["code"],
                         "accepted")
        # Gönderen tarafta da aynı yerel görünüm vardır. Durum eşler arası taşınmaz.
        self.assertEqual((await self.rpc(b, "decisions"))["items"][0]["durum"], "open")


class Files(V11):
    async def test_preview_non_files_are_unknown(self):
        mid = await self.message(self.b)
        for key in (mid, 999999):
            with self.assertRaisesRegex(Fault, "unknown_ref"):
                await self.rpc(self.a, "purge.preview", id=key)


    async def test_preview_sender_copy_and_partial_untouched(self):
        a, b = self.a, self.b
        data = os.urandom(70000)
        draft = await self.send_file(a, data)
        giden = a.root / "var/lib/kovan/giden" / draft["id"]
        self.assertTrue(giden.exists())
        # Kısmi gelen aktarım: DB'de transferring ve diskte .part.
        partial = "00000000-0000-4000-8000-00000000aaaa"
        part = b.root / "var/lib/kovan/gelen" / (partial + ".part")
        part.write_bytes(b"yarim")
        part.chmod(0o600)
        b.store.write(lambda tx: (tx.execute(
            """INSERT INTO items(s,id,dir,type,state,created,origin)
               VALUES(?,?,'in','file.offer','transferring',0,'peer')""", (b.delivery.s, partial)),
            tx.execute("""INSERT INTO files VALUES(?,?,'p','application/octet-stream','code',
                          100,65536,?,5,'transferring',NULL,0)""", (b.delivery.s, partial, "0"*64)),
            tx.execute("UPDATE files SET updated=0", ())))
        preview = await self.rpc(a, "purge.preview", gonderilen=True)
        self.assertEqual([i["id"] for i in preview["items"]], [draft["id"]])
        self.assertEqual(preview["toplam_bayt"], len(data))
        self.assertTrue(giden.exists(), "önizleme silmez")
        code, lines, _ = await self.cli(b, "dosya", "temizle", "--once", "1", "--onizle")
        result = lines[0]["data"]
        self.assertEqual(code, 0)
        self.assertEqual(result["dokunulmayan_devam_eden"], 1)
        self.assertNotIn(partial, [i["id"] for i in result["items"]])
        self.assertEqual(await self.rpc(b, "purge", once=1),
                         {"purged": 1, "bayt": len(data)})
        self.assertTrue(part.exists(), "kısmi aktarım asla silinmez")
        self.assertEqual(one(b, "SELECT state FROM files WHERE id=?", partial)["state"],
                         "transferring")
        b.store.write(lambda tx: tx.execute("UPDATE files SET state='failed' WHERE id=?", (partial,)))
        self.assertEqual((await self.rpc(b, "purge.preview", once=1))["items"], [])
        self.assertEqual((await self.rpc(b, "purge", once=1))["purged"], 0)
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.rpc(b, "purge", id=partial)
        self.assertEqual(part.read_bytes(), b"yarim")
        self.assertEqual(await self.rpc(a, "purge", gonderilen=True),
                         {"purged": 1, "bayt": len(data)})
        self.assertFalse(giden.exists())
        code, lines, _ = await self.cli(a, "dosya", "temizle", "--gonderilen", "--onizle")
        self.assertEqual(lines[0]["data"]["items"], [])

    async def test_sender_copy_deleted_only_after_verified_complete(self):
        a, b = self.a, self.b
        cfg = self.config[b.root]
        cfg["dosya"]["gonderilen_sil"] = True
        await self.reload_b()
        draft = await self.send_file(b, os.urandom(1000))
        # DB önce purged olur, kopya ACK sonrası silinir; ikisini birlikte bekle.
        copy = b.root / "var/lib/kovan/giden" / draft["id"]
        await until(lambda: one(b, "SELECT state FROM files WHERE id=?", draft["id"])["state"]
                    == "purged" and not copy.exists())
        self.assertEqual(one(b, "SELECT code FROM audit WHERE action='purge'")["code"],
                         "sender-copy")
        self.assertEqual(one(a, "SELECT state FROM files WHERE id=?", draft["id"])["state"],
                         "complete")
        self.assertTrue((a.root / "var/lib/kovan/gelen" / (draft["id"] + ".bin")).exists())
        trace = await self.rpc(b, "trace", id=draft["id"])
        self.assertTrue(trace["son_adim"]["makbuz"]["complete"])
        # Kapalı ayarda gönderen kopyası kalır.
        other = await self.send_file(a, os.urandom(1000), "ikinci.bin")
        self.assertEqual(one(a, "SELECT state FROM files WHERE id=?", other["id"])["state"],
                         "complete")
        self.assertTrue((a.root / "var/lib/kovan/giden" / other["id"]).exists())

    async def test_retention_only_with_explicit_setting(self):
        a, b = self.a, self.b
        draft = await self.send_file(a, os.urandom(2000))
        b.store.write(lambda tx: tx.execute("UPDATE files SET updated=0", ()))
        self.assertEqual(b.store.write(lambda tx: uygulama.retention(tx, b)), [])
        cfg = self.config[b.root]
        cfg["dosya"]["saklama_gun"] = 1
        await self.reload_b()
        b = self.b
        b.store.write(lambda tx: tx.execute("UPDATE files SET updated=0", ()))
        rows = b.store.write(lambda tx: uygulama.retention(tx, b))
        self.assertEqual([r["id"] for r in rows], [draft["id"]])
        self.assertEqual(one(b, "SELECT code FROM audit WHERE action='purge'")["code"],
                         "retention")
        self.assertEqual(one(b, "SELECT state FROM files")["state"], "purged")


class BoundedDiscussion(V11):
    def runner(self, ctx, usage):
        script = ctx.root / "claude"
        script.write_text(f"#!{sys.executable} -B\n" + """
import json, sys
from pathlib import Path
json.load(sys.stdin)
doc = dict(type="result", subtype="success", is_error=False,
           result=json.dumps({"type": "msg", "text": "Otomatik yanıt"}))
usage = json.loads(Path("../usage").read_text())
if usage is not None:
    doc["usage"] = usage
print(json.dumps(doc))
""")
        script.chmod(0o700)
        (ctx.root / "empty").mkdir(exist_ok=True)
        (ctx.root / "usage").write_text(json.dumps(usage))

    async def work(self, ctx, usage):
        self.runner(ctx, usage)
        job = await self.rpc(ctx, "job.take")
        self.assertTrue(job)
        with (patch.object(oto, "PROFILE", ctx.root), patch.object(oto, "_profile"),
              patch.dict(os.environ, PATH=str(ctx.root)),
              patch.object(ipc, "SOCKET", ctx.root / "run/kovan.sock")):
            await oto._work(job)
        return job

    async def test_scope_budget_restart_and_close_notice(self):
        a, b = self.a, self.b
        notices = []
        self.enter(patch.object(telegram, "_post", lambda root, text, deadline, peer:
                                notices.append(text) or "sent"))
        secret = b.root / "etc/kovan/telegram.json"
        secret.write_bytes(canonical(dict(bot_token="test", chat_id="1")))
        secret.chmod(0o600)
        root = await self.message(a, "Tartışalım")
        cfg = self.config[b.root]
        cfg["telegram"]["acik"] = True
        cfg["otomatik"].update(kapsam="konular", konular=[root], bitis=FUTURE,
                               konu_tur_siniri=5, gunluk_sinir=50, konu_token_butcesi=100)
        cfg["otomatik"]["izinler"]["arac_sun"] = False
        await self.reload_b()
        b = self.b
        # Önceki rev'deki bekleyen iş atlanır. Yeni gelen yalnız izinli konuda iş açar.
        await self.message(a, "Birinci", root)
        await self.work(b, {"input_tokens": 70, "output_tokens": 15})
        await until(lambda: one(a, "SELECT count(*) AS n FROM items WHERE dir='in'")["n"] == 1)
        await until(lambda: any("konu bütçesi %80" in n for n in notices))
        other = await self.message(a, "Başka konu")
        self.assertFalse(await self.rpc(b, "job.take"))
        status = await self.rpc(b, "auto.status")
        self.assertEqual((status["kapsam"], status["konular"], status["konu_token_butcesi"]),
                         ("konular", 1, 100))
        await self.restart_b()
        b = self.b
        used = one(b, "SELECT used,warned FROM thread_tokens WHERE thread=?", root)
        self.assertEqual((used["used"], used["warned"]), (85, 1))
        await self.message(a, "İkinci", root)
        await self.work(b, {"input_tokens": 10, "output_tokens": 5})
        await until(lambda: any("konu kapandı" in n for n in notices))
        done = [n for n in notices if "konu kapandı" in n]
        self.assertEqual(done, [f"Kovan · konu kapandı · {root[:6]} · token bütçesi · açık 0"])
        self.assertEqual(len([n for n in notices if "%80" in n]), 1)
        await self.message(a, "Üçüncü", root)
        self.assertFalse(await self.rpc(b, "job.take"))
        with self.assertRaisesRegex(Fault, "policy"):
            await self.rpc(b, "draft.msg", baslik="Konu", metin="x", yanit=root, otomatik=True)
        with self.assertRaisesRegex(Fault, "policy"):
            await self.rpc(b, "draft.msg", baslik="Konu", metin="x", yanit=other, otomatik=True)
        for text in notices:
            for secret_text in ("Tartışalım", "Birinci", "İkinci", "Otomatik yanıt"):
                self.assertNotIn(secret_text, text)
        view = await self.rpc(b, "permissions")
        self.assertEqual(view["otomasyon"]["konular"][0]["token"], 100)

    async def test_reload_keeps_usage_and_blocks_late_action(self):
        b = self.b
        root = await self.message(self.a)
        job = await self.rpc(b, "job.take")
        self.config[b.root]["otomatik"]["gunluk_sinir"] = 7
        await self.reload_b()
        await self.message(self.a, "ikinci", root)
        self.assertFalse(await self.rpc(b, "job.take"))
        ref = dict(trigger_id=job["trigger_id"], lease=job["lease"])
        usage = dict(input_tokens=80, output_tokens=10)
        with self.assertRaisesRegex(Fault, "policy"):
            await self.rpc(b, "job.finish", **ref, policy_rev=job["policy_rev"],
                           action=dict(type="msg", text="geç"), usage=usage)
        await self.rpc(b, "job.fail", **ref, code="policy", usage=usage)
        self.assertEqual(one(b, "SELECT used FROM thread_tokens")["used"], 90)
        self.assertTrue(await self.rpc(b, "job.take"))

    async def test_restart_notifies_unmeasured_once(self):
        notices = []
        self.enter(patch.object(telegram, "_post", lambda *args: notices.append(args[1]) or "sent"))
        await self.enable_bot(self.b)
        await self.message(self.a)
        self.assertTrue(await self.rpc(self.b, "job.take"))
        for _ in range(2):
            await self.restart_b()
            self.assertEqual(one(self.b, "SELECT count(*) AS n FROM notices "
                                "WHERE kind='thread_done' AND reason='olcum'")["n"], 1)

    async def test_missing_usage_stops_automation(self):
        b = self.b
        root = await self.message(self.a, "Ölçüm")
        await self.work(b, None)
        self.assertEqual(one(b, "SELECT state,reason FROM auto_jobs"),
                         dict(state="failed", reason="olcum"))
        status = await self.rpc(b, "auto.status")
        self.assertEqual((status["reason"], status["olcum_durmasi"]), ("olcum", True))
        await self.message(self.a, "Yeniden", root)
        self.assertFalse(await self.rpc(b, "job.take"))
        code, lines, _ = await self.cli(b, "oto", "olcum-sifirla")
        self.assertEqual((code, lines[0]["data"]), (0, {"cleared": 1}))
        await self.message(self.a, "Sonra", root)
        self.assertTrue(await self.work(b, {"input_tokens": 1, "output_tokens": 1}))
        self.assertEqual(one(b, "SELECT count(*) AS n FROM auto_halts WHERE cleared IS NULL")["n"], 0)


class Commands(unittest.IsolatedAsyncioTestCase):
    async def test_cli_maps_to_closed_ipc_ops(self):
        uid = "00000000-0000-4000-8000-000000000001"
        cases = [
            ("konu liste", "threads", dict(sonra=0, adet=20)),
            ("konu liste --sonra 4 --adet 5", "threads", dict(sonra=4, adet=5)),
            ("gundem", "agenda", {}), ("gundem --kisa", "agenda", dict(kisa=True)),
            ("teslim --kod abcdef", "trace", dict(kod="abcdef")),
            ("teslim 7", "trace", dict(id=7)), ("teslim " + uid, "trace", dict(id=uid)),
            ("izinler", "permissions", {}),
            ("karar liste", "decisions", dict(sonra=0, adet=20)),
            ("karar liste --durum deferred", "decisions", dict(durum="deferred", sonra=0, adet=20)),
            ("karar isaretle 3 rejected", "decision.set", dict(id=3, durum="rejected")),
            ("oto olcum-sifirla", "auto.unhalt", {}),
            ("dosya temizle --gonderilen", "purge", dict(gonderilen=True)),
            ("dosya temizle 4 --onizle", "purge.preview", dict(id=4)),
            ("dosya temizle --once 2 --onizle", "purge.preview", dict(once=2)),
            ("dosya temizle --gonderilen --onizle", "purge.preview", dict(gonderilen=True)),
        ]
        for command, op, args in cases:
            with self.subTest(command=command):
                parsed = vars(cli._parser().parse_args(command.split()))
                parsed.pop("json")
                with patch.object(ipc, "call", return_value={}) as call, \
                        redirect_stdout(io.StringIO()):
                    await cli._execute(parsed.pop("op"), parsed, True)
                call.assert_awaited_once_with(op, args)
                ipc.validate(op, args)
        for command in ("teslim", "teslim 3 --kod abcdef", "dosya temizle --onizle",
                        "dosya temizle 3 --gonderilen", "karar isaretle 3 kabul",
                        "dinle --imlec 1 --sonra 1", "konu disa-aktar 3"):
            with self.subTest(command=command), self.assertRaisesRegex(Fault, "usage"):
                cli._parser().parse_args(command.split())
        for op, args in (("trace", {}), ("trace", dict(id=1, kod="abcdef")),
                         ("trace", dict(kod="ABCDEF")), ("purge", dict(gonderilen=False)),
                         ("purge.preview", dict(id=1, once=2)), ("export", {}),
                         ("decision.set", dict(id=1)), ("watch", dict(tur=[])),
                         ("watch", dict(tur=["job", "job"])), ("watch", dict(yon="both")),
                         ("job.finish", dict(trigger_id=uid, lease="A" * 43, policy_rev="0" * 64,
                                             action=dict(type="none"),
                                             usage=dict(input_tokens=1))),
                         ("agenda", dict(kisa=1))):
            with self.subTest(op=op, args=args), self.assertRaisesRegex(Fault, "schema"):
                ipc.validate(op, args)

    def test_markdown_helpers(self):
        self.assertEqual(cli._fenced("a"), "```text\na\n```")
        self.assertEqual(cli._fenced("x ```` y"), "`````text\nx ```` y\n`````")
        self.assertEqual(cli._visible("a\\b\x00\u202e\n"), "a\\\\b\\x00\\u202e\n")
