import hashlib
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kovan import ayar, politika as p
from kovan.kripto import public, stream_id
from kovan.protokol import canonical, decode
from kovan.sozlesme import Config, Fault, Peer
from tests.destek import DATA, HEX, ID, OTHER_ID, TOOL, FakeClock, body, identities
from tests.test_ayar import Accounts

USAGE = {"input_tokens": 100, "output_tokens": 20}


class Tx:
    """Gerçek CHECK ve FK'lerle bellekte, Store veya daemon gerektirmez."""
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        schema = Path(p.__file__).with_name("sema.sql")
        self.db.executescript(schema.read_text())

    def one(self, sql, params=()):
        row = self.db.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql, params=()):
        return list(map(dict, self.db.execute(sql, params)))

    def execute(self, sql, params=()):
        return self.db.execute(sql, params).rowcount


class Policy(unittest.TestCase):
    def setUp(self):
        system = Accounts()
        fake = patch.object(ayar, "SYSTEM", system)
        fake.start()
        self.addCleanup(fake.stop)
        self.agent, self.owner, self.runner = Peer(3, 13, 1), Peer(4, 14, 2), Peer(5, 15, 3)
        self.tx = Tx()
        self.addCleanup(self.tx.db.close)
        me, other = identities()
        self.s = stream_id(me.kid, other.kid)
        self.tx.execute("INSERT INTO streams VALUES(?,?,?,'server',1,1,'active',NULL,0)",
                        (self.s, me.kid, other.kid))
        self.auto = dict(acik=True, gunluk_sinir=100, model="opus", kasa=None,
                         izinler=dict(mesaj=True, arac_sun=False, arac_cagir=False,
                                      dosya=False, kod=False))
        self.raw = dict(yerel=dict(ajan="ajan", sahip="ajan", kosucu="runner"),
                        es=public(other), onay_kipi="ayni-hesap", otomatik=self.auto,
                        dosya=dict(azami_mib=1), telegram=dict(acik=True))
        self.clock = FakeClock()
        self.ctx = SimpleNamespace(clock=self.clock, delivery=Mock())
        self.cfg = self.ctx.cfg = Config(self.raw, HEX)
        binding = p.bind(self.ctx)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)

    def draft(self, kind="msg"):
        self.tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                        VALUES(?,?,'out',?,'draft',?,0,'human')""",
                        (self.s, ID, kind, DATA[kind]["thread"]))
        action = {"msg": "send_msg", "file.offer": "send_file", "tool.call": "send_call"}[kind]
        return p.freeze(self.tx, self.s, ID, action, DATA[kind], 3, self.cfg)

    def approve(self, digest, peer=None):
        return p.approve(self.tx, ID, digest, peer or self.agent, self.cfg)

    def test_digest_and_idempotent(self):
        digest = self.draft()
        view = p.preview(self.tx, ID, self.cfg)
        self.assertEqual(digest, hashlib.sha256(
            b"kovan/v1/approval\0" + canonical(view["intent"])).hexdigest())
        self.assertEqual(view["intent"]["data"], DATA["msg"])
        with self.assertRaises(Fault):
            self.approve(HEX)
        self.assertEqual(self.approve(digest), self.approve(digest))
        self.ctx.delivery.enqueue.assert_called_once_with(self.tx, "msg", ID, DATA["msg"])
        self.assertFalse(self.tx.all("SELECT * FROM auto_debits"))

    def test_changed_intent_and_peer(self):
        digest = self.draft()
        row = self.tx.one("SELECT intent FROM drafts")
        intent = decode(row["intent"], 65536)
        intent["data"]["text"] = "başka"
        self.tx.execute("UPDATE drafts SET intent=?", (canonical(intent),))
        with self.assertRaises(Fault):
            self.approve(digest)
        self.tx.execute("UPDATE drafts SET intent=?", (row["intent"],))
        self.raw["es"] = public(identities()[0])
        with self.assertRaises(Fault):
            self.approve(digest)
        self.ctx.delivery.enqueue.assert_not_called()

    def test_rev_needs_preview(self):
        old = self.draft()
        self.cfg = self.ctx.cfg = Config(self.raw, "a"*64)
        with self.assertRaises(Fault):
            self.approve(old)
        new = p.preview(self.tx, ID, self.cfg)["ozet"]
        self.assertNotEqual(old, new)
        with self.assertRaises(Fault):
            self.approve(old)
        self.assertEqual(self.approve(new)["state"], "queued")

    def test_owner_group(self):
        self.raw.update(onay_kipi="sahip-hesabi")
        self.raw["yerel"]["sahip"] = "owner"
        digest = self.draft()
        for peer in (self.agent, self.runner, Peer(4, 999, 0)):
            with self.assertRaises(Fault):
                self.approve(digest, peer)
        ayar.SYSTEM.members["owner"].remove(51)
        with self.assertRaises(Fault):
            self.approve(digest, self.owner)
        ayar.SYSTEM.members["owner"].append(51)
        self.approve(digest, self.owner)

    def test_changed_file(self):
        digest = self.draft("file.offer")
        self.file()
        self.tx.execute("UPDATE files SET sha256=?", ("a"*64,))
        with self.assertRaises(Fault):
            self.approve(digest)

    def file(self):
        self.tx.execute("""INSERT INTO files VALUES(?,?,'a','text/plain','code',1,65536,?,
                        0,'staged',NULL,0)""", (self.s, ID, HEX))

    def debit(self, id=ID, kind="msg"):
        p.debit(self.tx, id, kind, self.cfg, self.clock.wall)

    def test_limit_once_and_next_day(self):
        for i in range(100):
            self.debit(str(i))
        for i in (100, 101):
            with self.assertRaises(Fault):
                self.debit(str(i))
        self.assertEqual(self.tx.one("SELECT used,warned FROM auto_days"), dict(used=100,warned=1))
        self.assertEqual(len(self.tx.all("SELECT * FROM events WHERE kind='limit'")), 1)
        self.assertEqual(len(self.tx.all("SELECT * FROM notices")), 1)
        self.clock.advance(86400)
        self.debit()
        with self.assertRaises(Fault):
            self.debit()
        self.clock.advance(-86400)
        with self.assertRaises(Fault):
            self.debit(OTHER_ID)

    def test_jump_and_reset(self):
        self.debit()
        self.clock.wall += 300001
        with self.assertRaises(Fault):
            self.debit(OTHER_ID)
        p.check_clock(self.clock, reset=True)
        self.debit(OTHER_ID)

    def test_permissions_and_disabled(self):
        self.draft()
        for action in ("send_call", "run_call", "send_file"):
            with self.assertRaises(Fault):
                self.debit(kind=action)
        self.auto["acik"] = False
        with self.assertRaises(Fault):
            p.automatic(self.tx, ID, self.agent, self.cfg)
        self.auto["acik"] = True
        p.automatic(self.tx, ID, self.agent, self.cfg)
        self.assertEqual(self.tx.one("SELECT used FROM auto_days")["used"], 1)

    def test_code_requires_both(self):
        self.draft("file.offer")
        self.file()
        for file, code in ((True, False), (False, True)):
            self.auto["izinler"].update(dosya=file, kod=code)
            with self.assertRaises(Fault):
                self.debit(kind="file.offer")
        self.auto["izinler"].update(dosya=True, kod=True)
        self.debit(kind="file.offer")

    def test_serve_requires_catalog_permission(self):
        self.auto["izinler"]["arac_sun"] = True
        self.tx.execute("""INSERT INTO items(s,id,dir,type,state,created,origin)
                         VALUES(?,?,'in','tool.call','received',0,'peer')""", (self.s, ID))
        self.tx.execute("""INSERT INTO calls(s,id,name,rev,args,state)
                         VALUES(?,?,'saat',?,?,'received')""", (self.s, ID, HEX, b"{}"))
        self.tx.execute("INSERT INTO catalogs VALUES(?,'out',?,?,0)",
                        (self.s, HEX, canonical([TOOL])))
        with self.assertRaises(Fault):
            self.debit(kind="run_call")
        self.tx.execute("UPDATE catalogs SET tools=?", (canonical([dict(TOOL, otomatik_izinli=True)]),))
        self.debit(kind="run_call")

    def job(self, op, **args):
        if op == "finish":
            args.setdefault("usage", USAGE)
        return p.job(self.tx, "job."+op, args, self.runner, self.cfg)

    def trigger(self):
        self.tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                        VALUES(?,?,'in','msg','accepted',?,0,'peer')""", (self.s, ID, ID))
        self.tx.execute("INSERT INTO threads VALUES(?,?,'konu',0)", (self.s, ID))
        self.tx.execute("INSERT INTO messages VALUES(?,?,?,NULL,'metin')", (self.s, ID, ID))
        for _ in range(2):
            p.schedule(self.tx, body(), self.cfg, self.clock.wall)
        job = self.job("take")
        self.assertFalse(self.job("take"))
        return {k: job[k] for k in ("trigger_id", "lease", "policy_rev")}

    def test_f1_sor_reason_local_only(self):
        from kovan.cli import render
        reason = "gizli\n\x1b|"
        result = self.job("finish", **self.trigger(), action=dict(type="sor", text="öneri", neden=reason))
        mid = result["action_id"]
        from kovan.uygulama import _operation
        self.raw["onay_kipi"] = "sahip-hesabi"
        self.raw["yerel"]["sahip"] = "owner"
        self.ctx.delivery.s = self.s
        agent_view = _operation(self.tx, self.ctx, self.agent, "preview", {"id": mid})
        self.assertNotIn("neden", agent_view)
        draft = _operation(self.tx, self.ctx, self.owner, "preview", {"id": mid})
        self.assertEqual(draft.get("neden"), reason)
        self.assertIn(r"\x1b\x7c", render(draft, False))
        self.assertNotIn("gizli", repr(draft["intent"]))
        p.approve(self.tx, mid, draft["ozet"], self.owner, self.cfg)
        self.assertNotIn("gizli", repr(self.ctx.delivery.enqueue.call_args))
        for table in ("notices", "events", "audit"):
            self.assertNotIn("gizli", repr(self.tx.all("SELECT * FROM " + table)))

    def test_sor(self):
        args = self.trigger()
        action = dict(type="sor", text="öneri", neden="özel")
        result = self.job("finish", **args, action=action)
        self.assertEqual(self.job("finish", **args, action=action), result)
        draft = p.preview(self.tx, result["action_id"], self.cfg)
        self.assertEqual(draft["state"], "draft")
        self.assertEqual(draft["intent"]["data"]["reply_to"], ID)
        self.assertEqual(len(self.tx.all("SELECT * FROM events WHERE kind='approval'")), 1)
        self.assertEqual(len(self.tx.all("SELECT * FROM notices WHERE kind='approval'")), 1)
        self.assertFalse(self.tx.all("SELECT * FROM auto_debits"))
        self.ctx.delivery.enqueue.assert_not_called()

    def test_msg_finish_once(self):
        args = self.trigger()
        for _ in range(2):
            self.job("finish", **args, action=dict(type="msg", text="selam"))
        self.ctx.delivery.enqueue.assert_called_once()
        self.assertEqual(self.tx.one("SELECT used FROM auto_days")["used"], 1)

    def test_lease_timeout(self):
        args = self.trigger()
        with self.assertRaises(Fault):
            self.job("finish", **dict(args, lease="x"), action=dict(type="none"))
        self.clock.advance(630)
        with self.assertRaises(Fault):
            self.job("finish", **args, action=dict(type="none"))
        self.assertFalse(self.job("take"))
        self.assertEqual(self.tx.one("SELECT state FROM auto_jobs")["state"], "failed")

    def test_tool_job_frozen_catalog(self):
        self.auto["izinler"]["arac_cagir"] = True
        self.tx.execute("INSERT INTO catalogs VALUES(?,'in',?,?,0)", (self.s, HEX, canonical([TOOL])))
        args = self.trigger()
        self.tx.execute("UPDATE catalogs SET rev=?", ("f"*64,))
        action = {"type": "tool.call", "name": "saat", "args": {}}
        with self.assertRaisesRegex(Fault, "stale_catalog"):
            self.job("finish", **args, action=action)
        self.tx.execute("UPDATE catalogs SET rev=?", (HEX,))
        self.job("finish", **args, action=action)
        self.ctx.delivery.enqueue.assert_called_once()
        self.assertEqual(self.tx.one("SELECT state FROM calls")["state"], "queued")

    def test_none_job(self):
        self.assertEqual(self.job("finish", **self.trigger(), action={"type": "none"}),
                         dict(state="done", action_id=None))
        self.assertFalse(self.tx.all("SELECT * FROM drafts"))
        self.assertFalse(self.tx.all("SELECT * FROM auto_debits"))

    def test_instruction_shares_queue_and_survives_limits(self):
        self.ctx.delivery.s = self.s
        self.auto.update(gunluk_sinir=1, konu_tur_siniri=1)
        auto = self.trigger()
        first = p.telegram_reply(self.tx, ID, "Açıkla", self.agent)
        self.assertFalse(self.job("take"))
        sent = self.job("finish", **auto, action=dict(type="msg", text="Otomatik"))
        self.assertEqual(self.tx.one("SELECT auto_turns FROM items WHERE id=?", (ID,))["auto_turns"], 1)
        second = p.telegram_reply(self.tx, ID, "Bir de sor", self.agent)
        # v1.1: talimat tur sayacını sıfırlamaz. Talimat yanıtı da sayaca dokunmaz.
        self.assertEqual(self.tx.one("SELECT auto_turns FROM items WHERE id=?", (ID,))["auto_turns"], 1)
        for request in (first, second):
            job = self.job("take")
            self.assertEqual(job["job_id"], request["job_id"])
            self.assertEqual(job["trigger_id"], ID)
            self.assertEqual(self.job("finish", **auto, action=dict(type="none")), sent)
            ref = {k: job[k] for k in ("trigger_id", "lease", "policy_rev")}
            for action in (dict(type="tool.call", name="saat", args={}),
                           dict(type="msg", text=job["instruction"] + "\n")):
                with self.assertRaisesRegex(Fault, "policy"):
                    self.job("finish", **ref, action=action)
            result = self.job("finish", **ref, action=dict(type="msg", text="Ajandan"))
            self.assertEqual(self.job("finish", **ref, action=dict(type="none")), result)
        self.assertEqual(self.ctx.delivery.enqueue.call_count, 3)
        self.assertEqual(self.tx.one("SELECT used FROM auto_days")["used"], 1)
        self.assertEqual(len(self.tx.all("SELECT * FROM auto_debits")), 1)
        self.assertFalse(self.job("take"))

    def test_changed_plan(self):
        from kovan.araclar import Plan
        from dataclasses import asdict
        self.ctx.root = Path("/unused")
        self.tx.execute("""INSERT INTO items(s,id,dir,type,state,created,origin)
                         VALUES(?,?,'in','tool.call','pending_owner',0,'peer')""", (self.s, ID))
        self.tx.execute("""INSERT INTO calls(s,id,name,rev,args,state)
                         VALUES(?,?,'saat',?,?,'pending_owner')""", (self.s, ID, HEX, b"{}"))
        plan = Plan(["/usr/bin/date"], "/unused", 1, 256)
        data = dict(DATA["tool.call"], **asdict(plan))
        digest = p.freeze(self.tx, self.s, ID, "run_call", data, 1, self.cfg)
        with patch.object(p.araclar, "catalog"), patch.object(p.araclar, "plan", return_value=plan):
            plan.argv.append("-u")
            with self.assertRaisesRegex(Fault, "stale_catalog"):
                self.approve(digest)
            plan.argv.pop()
            for _ in range(2):
                self.assertEqual(self.approve(digest)["state"], "ready")
        self.assertEqual(len(self.tx.all("SELECT * FROM audit")), 1)
        self.ctx.delivery.enqueue.assert_not_called()

    def test_real_transaction_races(self):
        from concurrent.futures import ThreadPoolExecutor
        from kovan.depo import Store
        from kovan.teslim import Delivery
        from tests.destek import temp_root

        with temp_root() as root:
            store = Store.create(root, self.clock)
            try:
                local, remote = identities()
                store.write(lambda tx: tx.execute("INSERT INTO streams VALUES(?,?,?,'server',1,1,'active',NULL,0)",
                                                 (self.s, local.kid, remote.kid)))
                self.ctx.delivery = Delivery(store, local, ayar.remote(self.raw["es"]), Mock(), self.cfg)
                def draft(tx):
                    tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                               VALUES(?,?,'out','msg','draft',?,0,'human')""", (self.s, ID, ID))
                    return p.freeze(tx, self.s, ID, "send_msg", DATA["msg"], 3, self.cfg)
                digest = store.write(draft)
                def approve(_):
                    with p.bind(self.ctx):
                        return store.write(lambda tx: p.approve(tx, ID, digest, self.agent, self.cfg))

                def debit(id):
                    try:
                        store.write(lambda tx: p.debit(tx, id, "msg", self.cfg, self.clock.wall))
                        return True
                    except Fault as exc:
                        self.assertEqual(exc.field, "limit")
                        return False
                with ThreadPoolExecutor(2) as pool:
                    a, b = pool.map(approve, range(2))
                    self.assertEqual(a, b)
                    self.assertEqual(store.query("stream", {})["tx_next"], 2)
                    day = store.write(lambda tx: p.budget(tx, self.cfg, self.clock.wall))["day"]
                    store.write(lambda tx: tx.execute("UPDATE auto_days SET used=99 WHERE day=?", (day,)))
                    self.assertEqual(sum(pool.map(debit, (ID, OTHER_ID))), 1)
            finally:
                store.close()
