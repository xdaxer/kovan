"""v1.1 madde 5: sınırlı tartışma, konu başına token bütçesi ve içeriksiz kapanış."""

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kovan import ayar, daemon, politika as p, uygulama
from kovan.kripto import public, stream_id
from kovan.sozlesme import Config, Fault, Peer
from tests.destek import HEX, FakeClock, identities, temp_root
from tests.test_ayar import Accounts
from tests.test_politika import Tx

T1 = "00000000-0000-4000-8000-0000000000a1"
T2 = "00000000-0000-4000-8000-0000000000b2"
# FakeClock 2026-01-01T00:00:00Z ile başlar.
FUTURE = "2026-01-02T00:00:00Z"
USAGE = {"input_tokens": 100, "output_tokens": 20}


def uid(n):
    return f"00000000-0000-4000-8000-{n:012x}"


class Bounded(unittest.TestCase):
    def setUp(self):
        fake = patch.object(ayar, "SYSTEM", Accounts())
        fake.start()
        self.addCleanup(fake.stop)
        # ayni-hesap kipinde sahip ve ajan aynı UID'dir.
        self.agent, self.runner = Peer(3, 13, 1), Peer(5, 15, 3)
        self.owner = self.agent
        self.tx = Tx()
        self.addCleanup(self.tx.db.close)
        me, other = identities()
        self.s = stream_id(me.kid, other.kid)
        self.tx.execute("INSERT INTO streams VALUES(?,?,?,'server',1,1,'active',NULL,0)",
                        (self.s, me.kid, other.kid))
        self.auto = dict(acik=True, gunluk_sinir=100, konu_tur_siniri=10, model="opus",
                         kasa=None, kapsam="konular", konular=[T1], bitis=FUTURE,
                         konu_token_butcesi=1000,
                         izinler=dict(mesaj=True, arac_sun=False, arac_cagir=False,
                                      dosya=False, kod=False))
        self.raw = dict(yerel=dict(ajan="ajan", sahip="ajan", kosucu="runner"),
                        es=public(other), onay_kipi="ayni-hesap", otomatik=self.auto,
                        dosya=dict(azami_mib=1), telegram=dict(acik=True))
        self.clock = FakeClock()
        self.ctx = SimpleNamespace(clock=self.clock, delivery=Mock())
        self.ctx.delivery.s = self.s

        def enqueue(tx, kind, id, data):
            # Gerçek Delivery gibi öğeyi kuyruğa alınmış yap.
            tx.execute("UPDATE items SET state='queued' WHERE s=? AND id=?", (self.s, id))
        self.ctx.delivery.enqueue.side_effect = enqueue
        self.set_rev(HEX)
        binding = p.bind(self.ctx)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        self.serial = 100

    def set_rev(self, rev):
        self.cfg = self.ctx.cfg = Config(self.raw, rev)

    # Yardımcılar ---------------------------------------------------------------

    def incoming(self, thread, text="metin"):
        """Gelen mesajı kaydet ve otomatik iş planlamasını çalıştır. Mesaj id'sini döndürür."""
        self.serial += 1
        mid = thread if not self.tx.one("SELECT 1 FROM threads WHERE id=?", (thread,)) else uid(
            self.serial)
        self.tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                        VALUES(?,?,'in','msg','accepted',?,?,'peer')""",
                        (self.s, mid, thread, self.clock.wall))
        if mid == thread:
            self.tx.execute("INSERT INTO threads VALUES(?,?,'konu',0)", (self.s, thread))
        self.tx.execute("INSERT INTO messages VALUES(?,?,?,NULL,?)", (self.s, mid, thread, text))
        body = dict(type="msg", stream=self.s, id=mid,
                    data=dict(thread=thread, subject="konu", text=text, reply_to=None))
        p.schedule(self.tx, body, self.cfg, self.clock.wall)
        return mid

    def job(self, op, **args):
        return p.job(self.tx, "job." + op, args, self.runner, self.cfg)

    def take(self):
        return self.job("take")

    def finish(self, job, action=None, **extra):
        args = {k: job[k] for k in ("trigger_id", "lease", "policy_rev")}
        extra.setdefault("usage", USAGE)
        args.update(action=action or dict(type="msg", text="yanıt"), **extra)
        return self.job("finish", **args)

    def fail_job(self, job, **extra):
        return self.job("fail", trigger_id=job["trigger_id"], lease=job["lease"], **extra)

    def jobs(self):
        return self.tx.all("SELECT kind,state,reason,trigger_id FROM auto_jobs ORDER BY rowid")

    def notices(self, kind):
        return self.tx.all("SELECT * FROM notices WHERE kind=?", (kind,))

    def used(self, thread=T1):
        row = self.tx.one("SELECT * FROM thread_tokens WHERE thread=?", (thread,))
        return row or {}

    def draft(self, thread, author=3):
        self.serial += 1
        mid = uid(self.serial)
        self.tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                        VALUES(?,?,'out','msg','draft',?,0,'auto')""", (self.s, mid, thread))
        data = dict(thread=thread, subject="konu", text="taslak", reply_to=None)
        p.freeze(self.tx, self.s, mid, "send_msg", data, author, self.cfg)
        return mid

    # Kapsam ------------------------------------------------------------------

    def test_schedule_only_listed_threads(self):
        self.incoming(T1)
        self.incoming(T2)
        self.assertEqual([j["trigger_id"] for j in self.jobs()], [T1])
        job = self.take()
        self.assertEqual(job["permissions"], dict(self.auto["izinler"]))
        self.assertEqual(self.finish(job)["state"], "done")
        self.ctx.delivery.enqueue.assert_called_once()

    def test_propose_rechecks_scope_and_permission_change(self):
        self.incoming(T1)
        job = self.take()
        # Aynı rev altında bile öneri anında kapsam yeniden denetlenir.
        self.auto["konular"] = [T2]
        with self.assertRaises(Fault) as caught:
            self.finish(job)
        self.assertEqual((caught.exception.code, caught.exception.field), ("policy", "kapsam"))
        # Gerçek ayar değişimi yeni rev demektir ve eski iş tamamen reddedilir.
        self.auto["konular"] = [T1]
        self.set_rev("a" * 64)
        with self.assertRaisesRegex(Fault, "policy"):
            self.finish(job)
        self.ctx.delivery.enqueue.assert_not_called()
        self.assertFalse(self.tx.all("SELECT * FROM drafts"))

    def test_approve_rechecks_scope_for_direct_otomatik(self):
        self.incoming(T1)
        self.incoming(T2)
        outside = self.draft(T2)
        with self.assertRaisesRegex(Fault, "policy"):
            p.automatic(self.tx, outside, self.agent, self.cfg)
        inside = self.draft(T1)
        self.auto["konular"] = [T2]
        with self.assertRaises(Fault) as caught:
            p.automatic(self.tx, inside, self.agent, self.cfg)
        self.assertEqual(caught.exception.field, "kapsam")
        self.auto["konular"] = [T1]
        self.assertEqual(p.automatic(self.tx, inside, self.agent, self.cfg)["state"], "queued")
        self.ctx.delivery.enqueue.assert_called_once()

    def test_new_thread_never_automatic_in_bounded_mode(self):
        self.serial += 1
        mid = uid(self.serial)
        self.tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                        VALUES(?,?,'out','msg','draft',?,0,'auto')""", (self.s, mid, mid))
        p.freeze(self.tx, self.s, mid, "send_msg",
                 dict(thread=mid, subject="yeni", text="x", reply_to=None), 3, self.cfg)
        with self.assertRaisesRegex(Fault, "policy"):
            p.automatic(self.tx, mid, self.agent, self.cfg)

    def test_tool_and_run_call_debit_blocked(self):
        # Sınırlı tartışma yalnız mesaj izni taşır. Gelen çağrı sahip onayına düşer.
        with self.assertRaisesRegex(Fault, "policy"):
            p.debit(self.tx, uid(1), "run_call", self.cfg, self.clock.wall)

    # Süre ----------------------------------------------------------------------

    def test_expiry_stops_and_notifies_once(self):
        self.incoming(T1)
        first = self.jobs()[0]
        self.assertEqual(first["state"], "pending")
        self.clock.advance(86400)
        p.check_clock(self.clock, reset=True)
        self.incoming(T1, "süre sonrası")
        self.assertEqual(len(self.jobs()), 1)
        self.assertFalse(self.take())
        self.assertEqual(self.jobs()[0]["reason"], "bitis")
        p.housekeeping(self.tx, self.cfg, self.clock.wall)
        p.housekeeping(self.tx, self.cfg, self.clock.wall)
        done, = self.notices("thread_done")
        self.assertEqual((done["reason"], done["open_count"]), ("sure", 0))
        self.assertEqual(done["item_n"], self.tx.one("SELECT n FROM items WHERE id=?", (T1,))["n"])

    def test_expiry_between_take_and_finish(self):
        self.auto["bitis"] = "2026-01-01T00:01:00Z"
        self.incoming(T1)
        job = self.take()
        self.clock.advance(120)
        p.check_clock(self.clock, reset=True)
        with self.assertRaisesRegex(Fault, "policy"):
            self.finish(job)
        self.ctx.delivery.enqueue.assert_not_called()

    # Telegram talimatı ---------------------------------------------------------

    def test_telegram_does_not_reset_turns_or_renew_expiry(self):
        self.auto["konu_tur_siniri"] = 1
        self.incoming(T1)
        self.finish(self.take())
        self.assertEqual(self.tx.one("SELECT auto_turns FROM items WHERE id=?", (T1,))["auto_turns"], 1)
        self.assertEqual(self.notices("thread_done")[0]["reason"], "tur")
        self.assertFalse(self.notices("thread_limit"))
        request = p.telegram_reply(self.tx, T1, "Şunu da sor", self.owner)
        self.assertEqual(self.tx.one("SELECT auto_turns FROM items WHERE id=?", (T1,))["auto_turns"], 1)
        self.incoming(T1, "devam")
        job = self.take()
        self.assertEqual(job["job_id"], request["job_id"])
        self.finish(job, dict(type="msg", text="Sahibin isteğiyle"), usage=USAGE)
        # Talimat yanıtı gider ama sayaca ve süreye dokunmaz. Otomatik iş açılmaz.
        self.assertEqual(self.tx.one("SELECT auto_turns FROM items WHERE id=?", (T1,))["auto_turns"], 1)
        self.assertEqual(self.auto["bitis"], FUTURE)
        self.incoming(T1, "bir daha")
        self.assertFalse(self.take())
        self.assertEqual(self.tx.one("SELECT code FROM audit WHERE action='send_msg' "
                                     "ORDER BY n DESC LIMIT 1")["code"], "telegram-talimat")

    def test_owner_resume_still_resets(self):
        self.auto["konu_tur_siniri"] = 1
        self.incoming(T1)
        self.finish(self.take())
        self.tx.execute("UPDATE items SET auto_turns=0 WHERE id=?", (T1,))
        self.incoming(T1, "devam")
        self.assertTrue(self.take())

    # Token bütçesi ---------------------------------------------------------------

    def test_budget_single_warning_then_stop(self):
        self.incoming(T1)
        self.finish(self.take(), usage={"input_tokens": 800, "output_tokens": 50})
        self.assertEqual((self.used()["used"], self.used()["warned"]), (850, 1))
        self.assertEqual(len(self.notices("thread_budget")), 1)
        self.incoming(T1, "iki")
        self.finish(self.take(), usage={"input_tokens": 90, "output_tokens": 10,
                                        "cache_read_input_tokens": 0})
        self.assertEqual(self.used()["used"], 950)
        self.assertEqual(len(self.notices("thread_budget")), 1, "tek uyarı")
        self.assertFalse(self.notices("thread_done"))
        self.incoming(T1, "üç")
        self.finish(self.take(), usage={"input_tokens": 40, "output_tokens": 10,
                                        "cache_creation_input_tokens": 5})
        self.assertEqual(self.used()["used"], 1005)
        done, = self.notices("thread_done")
        self.assertEqual(done["reason"], "butce")
        # %100 sonrası yeni otomatik iş başlamaz. Doğrudan --otomatik de aynı konuda durur.
        self.incoming(T1, "dört")
        self.assertFalse(self.take())
        with self.assertRaises(Fault) as caught:
            p.automatic(self.tx, self.draft(T1), self.agent, self.cfg)
        self.assertEqual(caught.exception.field, "konu_token")
        self.assertEqual(self.ctx.delivery.enqueue.call_count, 3)
        self.assertEqual(self.tx.one("SELECT used FROM auto_days")["used"], 3)

    def test_budget_reached_while_pending(self):
        self.incoming(T1)
        job = self.take()
        self.incoming(T1, "bekleyen")
        self.finish(job, usage={"input_tokens": 1000, "output_tokens": 0})
        self.assertEqual(self.jobs()[1]["state"], "skipped")
        self.assertEqual(self.jobs()[1]["reason"], "konu_token")
        self.assertEqual(len(self.notices("thread_budget")), 1)
        self.assertEqual(len(self.notices("thread_done")), 1)

    def test_daily_and_turn_limits_still_apply(self):
        self.auto["gunluk_sinir"] = 1
        self.incoming(T1)
        self.finish(self.take())
        self.incoming(T1, "iki")
        self.assertFalse(self.take())
        self.assertEqual(self.tx.one("SELECT used FROM auto_days")["used"], 1)

    def test_instruction_usage_counts_separately(self):
        self.incoming(T1)
        p.telegram_reply(self.tx, T1, "Açıkla", self.owner)
        self.finish(self.take())  # otomatik iş
        talimat = self.take()
        self.finish(talimat, dict(type="none"), usage={"input_tokens": 5000, "output_tokens": 0})
        self.assertEqual((self.used()["used"], self.used()["owner_used"], self.used()["jobs"]),
                         (120, 5000, 2))
        self.assertFalse(self.notices("thread_done"))

    # Ölçüm yok -------------------------------------------------------------------

    def test_missing_usage_halts_until_owner_clears(self):
        self.incoming(T1)
        result = self.finish(self.take(), usage=None)
        self.assertEqual(result, dict(state="failed", action_id=None))
        self.assertEqual(self.jobs()[0]["reason"], "olcum")
        self.ctx.delivery.enqueue.assert_not_called()
        self.assertEqual(self.tx.one("SELECT reason FROM auto_halts")["reason"], "olcum")
        self.assertEqual(self.notices("thread_done")[0]["reason"], "olcum")
        self.incoming(T1, "iki")
        self.assertFalse(self.take())
        with self.assertRaises(Fault) as caught:
            p.automatic(self.tx, self.draft(T1), self.agent, self.cfg)
        self.assertEqual(caught.exception.field, "olcum")
        # Sahip talimatı ölçüm durmasından bağımsız işler.
        p.telegram_reply(self.tx, T1, "Yine de yanıtla", self.owner)
        self.assertEqual(self.take()["kind"], "talimat")
        self.assertEqual(p.unhalt(self.tx, self.s, 4, self.clock.wall), 1)
        self.assertEqual(p.unhalt(self.tx, self.s, 4, self.clock.wall), 0)
        self.tx.execute("UPDATE auto_jobs SET state='done' WHERE state='running'")
        self.incoming(T1, "üç")
        self.assertEqual(self.take()["trigger_id"], self.jobs()[-1]["trigger_id"])

    def test_missing_usage_field_is_unmeasured(self):
        self.incoming(T1)
        job = self.take()
        args = {k: job[k] for k in ("trigger_id", "lease", "policy_rev")}
        self.assertEqual(self.job("finish", **args, action=dict(type="none"))["state"], "failed")
        self.assertEqual(self.jobs()[0]["reason"], "olcum")
        self.assertTrue(p.halted(self.tx, self.s))

    def test_invalidated_job_keeps_lease_for_usage_only(self):
        self.incoming(T1)
        job = self.take()
        daemon._invalidate(self.tx, self.ctx, False)
        self.incoming(T1, "iki")
        self.assertFalse(self.take())
        with self.assertRaisesRegex(Fault, "policy"):
            self.finish(job)
        for _ in range(2):
            self.fail_job(job, code="policy", usage=USAGE)
        self.assertEqual(self.used()["used"], 120)
        self.assertTrue(self.take())

    def services(self):
        ctx = self.ctx
        ctx.root, ctx.mode = Path("/test"), "server"
        ctx.fault = ctx.catalog = None
        ctx.stop, ctx.wake = asyncio.Event(), asyncio.Event()
        ctx.store = Mock()
        ctx.store.write.side_effect = lambda fn: fn(self.tx)
        self.raw["dinle"] = {}
        self.raw["es"]["url"] = ""
        services = daemon._Services(ctx)
        services.start = Mock()
        catalog = SimpleNamespace(rev=HEX, public=[])
        for mock in (patch.object(ayar, "remote", return_value=None),
                     patch.object(daemon.araclar, "read_catalog", return_value=catalog)):
            mock.start()
            self.addCleanup(mock.stop)
        ctx.peer = None
        return services

    def assert_usage_only(self, job):
        with self.assertRaises(Fault) as err:
            self.finish(job)
        self.assertEqual(err.exception.code, "policy")
        for _ in range(2):
            self.fail_job(job, code="policy", usage=USAGE)
        self.assertEqual(self.used()["used"], 120)
        self.assertFalse(p.halted(self.tx, self.s))

    def test_fault_recovery_keeps_usage_lease(self):
        services = self.services()
        asyncio.run(services(self.cfg))
        self.incoming(T1)
        job = self.take()
        asyncio.run(services(Fault("schema")))
        asyncio.run(services(self.cfg))
        self.assertEqual(self.jobs()[0]["state"], "running")
        self.assert_usage_only(job)

    def test_startup_after_invalid_config_expires_old_lease(self):
        services = self.services()
        self.incoming(T1)
        self.take()
        asyncio.run(services(Fault("schema")))
        asyncio.run(services(self.cfg))
        self.assertTrue(p.halted(self.tx, self.s))
        self.assertEqual(self.jobs()[0]["reason"], "timeout")

    def peer_catalog(self, rev, tools=None):
        self.ctx.fault, self.ctx.stop = None, asyncio.Event()
        body = dict(stream=self.s, id=uid(500), type="tool.list",
                    data=dict(rev=rev, tools=tools or []))
        uygulama.apply_incoming(self.tx, body, None)

    def test_peer_catalog_change_and_revert_keeps_usage_only(self):
        self.peer_catalog(HEX)
        self.incoming(T1)
        job = self.take()
        self.peer_catalog("b" * 64)
        self.peer_catalog(HEX)
        self.assert_usage_only(job)

    def test_first_peer_catalog_invalidates_running_job(self):
        self.incoming(T1)
        job = self.take()
        self.peer_catalog(HEX)
        self.assert_usage_only(job)

    def test_peer_catalog_change_skips_pending_jobs(self):
        self.peer_catalog(HEX)
        self.incoming(T1)
        self.incoming(T1, "ikinci")
        self.peer_catalog("b" * 64)
        self.peer_catalog(HEX)
        self.assertFalse(self.take())
        self.assertEqual([(r["state"], r["reason"]) for r in self.jobs()],
                         [("skipped", "policy")] * 2)
        fresh = self.incoming(T1, "yeni")
        self.assertEqual(self.take()["trigger_id"], fresh)

    def test_identical_peer_catalog_preserves_pending_job(self):
        self.peer_catalog(HEX)
        self.incoming(T1)
        self.peer_catalog(HEX)
        self.assertEqual(self.take()["trigger_id"], T1)

    def test_peer_catalog_change_with_running_and_pending_jobs(self):
        self.peer_catalog(HEX)
        self.incoming(T1)
        job = self.take()
        self.incoming(T1, "bekleyen")
        self.peer_catalog("b" * 64)
        self.assert_usage_only(job)
        self.assertFalse(self.take())
        self.assertEqual(self.jobs()[-1]["state"], "skipped")

    def test_identical_peer_catalog_preserves_job(self):
        self.peer_catalog(HEX)
        self.incoming(T1)
        job = self.take()
        self.peer_catalog(HEX)
        self.assertEqual(self.finish(job)["state"], "done")

    def test_policy_timeout_halts(self):
        self.incoming(T1)
        job = self.take()
        daemon._invalidate(self.tx, self.ctx, True)
        self.fail_job(job, code="timeout")
        self.assertTrue(p.halted(self.tx, self.s))
        self.assertEqual(len(self.notices("thread_done")), 1)

    def test_bad_usage_cannot_send(self):
        for value in (0, 2**40, p.MAX_JOB_TOKENS):
            self.assertIsNone(p.tokens(dict(input_tokens=value, output_tokens=value)))
        self.incoming(T1)
        result = self.finish(self.take(), usage=dict(input_tokens=0, output_tokens=0))
        self.assertEqual(result, dict(state="failed", action_id=None))
        self.assertTrue(p.halted(self.tx, self.s))

    def test_fail_usage_semantics(self):
        self.incoming(T1)
        self.fail_job(self.take(), code="schema", usage={"input_tokens": 30, "output_tokens": 2})
        self.assertEqual(self.used()["used"], 32)
        self.assertFalse(p.halted(self.tx, self.s))
        self.incoming(T1, "üç")
        self.fail_job(self.take(), code="timeout", usage=None)
        self.assertTrue(p.halted(self.tx, self.s))

    def test_lease_timeout_halts(self):
        self.incoming(T1)
        self.take()
        self.clock.advance(631)
        p.check_clock(self.clock, reset=True)
        self.assertFalse(self.take())
        self.assertEqual(self.jobs()[0]["reason"], "timeout")
        self.assertTrue(p.halted(self.tx, self.s))

    # Kapanış bildirimi -----------------------------------------------------------

    def test_thread_done_counts_open_items_without_content(self):
        self.auto["konu_tur_siniri"] = 1
        self.incoming(T1)
        decided = self.incoming(T1, "KARAR: gizli karar metni")
        self.incoming(T1, "KARAR: açık karar\nayrıntı")
        self.tx.execute("INSERT INTO decisions VALUES(?,?,'accepted',4,0)", (self.s, decided))
        self.draft(T1)
        self.finish(self.take())
        done, = self.notices("thread_done")
        self.assertEqual((done["reason"], done["open_count"]), ("tur", 2))
        from kovan.telegram import format_thread_notice
        text = format_thread_notice("thread_done", T1.replace("-", "")[:6], done["reason"],
                                    done["open_count"])
        self.assertEqual(text, "Kovan · konu kapandı · 000000 · tur sınırı · açık 2")
        for table in ("notices", "events", "audit"):
            self.assertNotIn("gizli", repr(self.tx.all("SELECT * FROM " + table)))


class Persistence(unittest.TestCase):
    """Sayaç, uyarı bayrağı ve ölçüm durması yeniden başlatmada korunur."""

    def test_restart_keeps_counter_warning_and_halt(self):
        from kovan.depo import Store
        with patch.object(ayar, "SYSTEM", Accounts()), temp_root() as root:
            clock = FakeClock()
            me, other = identities()
            s = stream_id(me.kid, other.kid)
            auto = dict(acik=True, gunluk_sinir=100, konu_tur_siniri=10, model="opus", kasa=None,
                        konu_token_butcesi=100, izinler=dict(mesaj=True, arac_sun=False,
                                                             arac_cagir=False, dosya=False,
                                                             kod=False))
            cfg = Config(dict(otomatik=auto, telegram=dict(acik=True)), HEX)
            store = Store.create(root, clock)

            def setup(tx):
                tx.execute("INSERT INTO streams VALUES(?,?,?,'server',1,1,'active',NULL,0)",
                           (s, me.kid, other.kid))
                tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                              VALUES(?,?,'in','msg','accepted',?,0,'peer')""", (s, T1, T1))
                tx.execute("INSERT INTO threads VALUES(?,?,'konu',0)", (s, T1))
                tx.execute("INSERT INTO messages VALUES(?,?,?,NULL,'x')", (s, T1, T1))
            store.write(setup)
            row = dict(trigger_id=T1, kind="auto", job_id=T1)
            store.write(lambda tx: p.meter(tx, cfg, s, row, {"input_tokens": 85,
                                                             "output_tokens": 0}, 0))
            store.write(lambda tx: p.meter(tx, cfg, s, dict(row, job_id=uid(9)), None, 0))
            store.close()
            store = Store.open(root, clock)
            try:
                state = store.write(lambda tx: tx.one("SELECT * FROM thread_tokens", ()))
                self.assertEqual((state["used"], state["warned"], state["jobs"]), (85, 1, 2))
                self.assertTrue(store.write(lambda tx: p.halted(tx, s)))
                store.write(lambda tx: p.meter(tx, cfg, s, row, {"input_tokens": 15,
                                                                 "output_tokens": 0}, 0))
                kinds = store.write(lambda tx: [r["kind"] for r in tx.all(
                    "SELECT kind FROM notices ORDER BY key", ())])
                # Ölçüm durması ve %100 bütçe ayrı kapanış olaylarıdır.
                self.assertEqual(sorted(kinds), ["thread_budget", "thread_done", "thread_done"])
                with self.assertRaises(Fault) as caught:
                    store.write(lambda tx: p.gate(tx, cfg, s, T1, 0))
                self.assertEqual(caught.exception.field, "olcum")
                store.write(lambda tx: p.unhalt(tx, s, 4, 0))
                with self.assertRaises(Fault) as caught:
                    store.write(lambda tx: p.gate(tx, cfg, s, T1, 0))
                self.assertEqual(caught.exception.field, "konu_token")
            finally:
                store.close()
