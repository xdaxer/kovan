import asyncio
import sqlite3
import unittest
from functools import partial
from unittest.mock import patch
from uuid import uuid4

from kovan import kripto
from kovan.depo import Store
from kovan.protokol import reference
from kovan.sozlesme import Config, Fault, Record
from kovan.teslim import Delivery
from tests.destek import DATA, HEX, ID, OTHER_ID, FakeClock, body, identities, temp_root


def remote(identity):
    bundle = kripto.public(identity)
    return kripto.pin(bundle, bundle["ed_fp"], bundle["x_fp"])


def incoming(tx, body, effect):
    stream, mid, data = body["stream"], body["id"], body["data"]
    if body["type"] == "msg":
        tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                      VALUES(?,?,'in','msg','accepted',?,0,'peer')""", (stream, mid, data["thread"]))
        if mid == data["thread"]:
            tx.execute("INSERT INTO threads VALUES(?,?,?,0)", (stream, mid, data["subject"]))
        tx.execute("INSERT INTO messages VALUES(?,?,?,?,?)",
                   (stream, mid, data["thread"], data["reply_to"], data["text"]))
        tx.execute("INSERT INTO events(s,kind,item_id,created) VALUES(?,'message',?,0)", (stream, mid))


class Pair(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.server, self.client = identities()
        self.s = kripto.stream_id(self.server.kid, self.client.kid)
        self.cfg = Config({"dosya": {"azami_mib": 1, "bosluk_mib": 64, "parca_kib": 64}}, HEX)
        self.a = self.make("server", self.server, self.client)
        self.b = self.make("client", self.client, self.server)

    def make(self, mode, me, peer):
        roots = temp_root()
        root = roots.__enter__()
        self.addCleanup(roots.__exit__, None, None, None)
        store = Store.create(root, self.clock)
        self.addCleanup(store.close)
        store.write(lambda tx: tx.execute(
            "INSERT INTO streams VALUES(?,?,?,?,1,1,'active',NULL,0)",
            (self.s, me.kid, peer.kid, mode)))
        return Delivery(store, me, remote(peer), incoming, self.cfg)

    def restart(self, side):
        side.store.close()
        store = Store.open(side.store.root, self.clock)
        self.addCleanup(store.close)
        result = Delivery(store, side.me, side.peer, incoming, self.cfg)
        result.recover()
        return result

    def one(self, sql, side=None):
        return (side or self.a).store.write(lambda tx: tx.one(sql, ()))

    def send(self, kind="msg", mid=ID, data=None):
        return self.b.store.write(lambda tx: self.b.enqueue(tx, kind, mid, data or DATA[kind]))

    def signed(self, kind="msg", **changes):
        return kripto.sign(self.client, body(kind, **changes))


class DeliveryTests(Pair):
    async def test_ambiguous_commit_reopens_before_retry(self):
        class LostCommit(sqlite3.Connection):
            armed = False

            def execute(self, sql, *args):
                cursor = super().execute(sql, *args)
                if sql.startswith("INSERT INTO inbox"):
                    self.armed = True
                if self.armed and sql == "COMMIT":
                    raise sqlite3.OperationalError()
                return cursor

        connect = partial(sqlite3.connect, factory=LostCommit)
        with patch("sqlite3.connect", connect):
            self.a = self.restart(self.a)
        record = self.signed()
        with self.assertRaisesRegex(Fault, "storage"):
            await self.a.receive(record)
        with self.assertRaisesRegex(Fault, "closed"):
            self.a.next_record()
        self.a = self.restart(self.a)
        self.assertEqual(self.one("SELECT rx_next FROM streams")["rx_next"], 2)
        self.assertEqual((await self.a.receive(record)).body["type"], "ack")
        self.assertEqual(self.one("SELECT count(*) AS n FROM messages")["n"], 1)

    async def test_lost_ack_restart_identical_and_single_effect(self):
        record = self.send()
        self.assertEqual(self.b.next_record(), record)
        self.assertEqual(self.one("SELECT state,tries FROM outbox", self.b),
                         {"state": "sent", "tries": 1})
        ack = await self.a.receive(record)
        self.assertEqual(ack.body["data"]["ref"], reference(record.body))
        self.clock.advance(60)
        self.a, self.b = self.restart(self.a), self.restart(self.b)
        self.assertEqual(self.b.next_record(), record)
        self.assertEqual(await self.a.receive(record), ack)
        self.b.confirm(ack)
        self.b.confirm(ack)
        self.assertIsNone(self.b.next_record())
        self.assertEqual(len(self.a.store.query("events", {"after": 0})["items"]), 1)
        self.assertEqual(self.one("SELECT count(*) AS n FROM messages")["n"], 1)
        self.assertEqual(self.one("SELECT tries,state FROM outbox", self.b),
                         {"tries": 2, "state": "acked"})

    async def test_parallel_receivers(self):
        record = self.signed()
        replies = await asyncio.gather(*(self.a.receive(record) for _ in range(5)))
        self.assertEqual(replies, [replies[0]]*5)
        self.assertEqual(self.one("SELECT rx_next FROM streams")["rx_next"], 2)

    async def test_precommit_rollback(self):
        def crash(tx, body, effect):
            incoming(tx, body, effect)
            raise RuntimeError()
        self.a.apply_incoming = crash
        with self.assertRaises(RuntimeError):
            await self.a.receive(self.signed())
        self.a = self.restart(self.a)
        self.assertIsNone(self.one("SELECT * FROM items"))
        self.assertIsNone(self.one("SELECT * FROM inbox"))
        self.assertEqual((await self.a.receive(self.signed())).body["type"], "ack")

    async def test_same_id_changed_content(self):
        await self.a.receive(self.signed())
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.a.receive(self.signed(data=dict(DATA["msg"], text="farklı")))
        self.assertEqual(self.one("SELECT state FROM streams")["state"], "frozen")
        with self.assertRaisesRegex(Fault, "closed"):
            self.a.next_record()

    async def test_same_seq_different_id(self):
        await self.a.receive(self.signed())
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.a.receive(self.signed(id=OTHER_ID))
        self.assertEqual(self.one("SELECT state FROM streams")["state"], "frozen")

    async def test_local_collision(self):
        self.a.store.write(lambda tx: self.a.enqueue(tx, "msg", ID, DATA["msg"]))
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.a.receive(self.signed())

    def old_queues(self, path, rejected_body=None):
        from contextlib import closing
        from kovan import depo

        with closing(sqlite3.connect(path)) as db:
            for table in ("inbox", "outbox"):
                schema = depo._queue_schema(table).replace("'relay.msg',", "")
                if rejected_body is not None:
                    schema = schema.replace(" OR outcome='rejected'", "")
                db.execute(f"ALTER TABLE {table} RENAME TO old_queue")
                db.execute(schema)
                if table == "inbox" and rejected_body is not None:
                    db.execute("""INSERT INTO inbox SELECT s,seq,id,type,digest,coalesce(body,?),
                               sig,receipt,received,outcome FROM old_queue""", (rejected_body,))
                else:
                    db.execute(f"INSERT INTO {table} SELECT * FROM old_queue")
                db.execute("DROP TABLE old_queue")
            db.execute("CREATE INDEX inbox_type ON inbox(s,type,seq)")
            db.execute("CREATE INDEX outbox_state ON outbox(s,state,seq)")
            db.commit()

    async def test_offline_relay_upgrade(self):
        from kovan import depo

        record = self.signed()
        ack = await self.a.receive(record)
        queued = self.a.store.write(lambda tx: self.a.enqueue(tx, "tool.list", OTHER_ID,
                                                              DATA["tool.list"]))
        root = self.a.store.root
        self.a.store.close()
        path = root / "var/lib/kovan/kovan.db"
        self.old_queues(path)
        with self.assertRaisesRegex(Fault, "schema"):
            Store.open(root, self.clock)
        depo.migrate_relay(root)
        self.assertEqual(path.with_name("kovan.db.pre-t2").stat().st_mode & 0o777, 0o600)
        self.a = self.restart(self.a)
        self.assertEqual(await self.a.receive(record), ack)
        self.assertEqual(self.a.next_record(), queued)
        relay = self.a.store.write(lambda tx: self.a.enqueue(tx, "relay.msg", str(uuid4()),
                                                             DATA["relay.msg"]))
        self.assertEqual(relay.body["seq"], 2)

    async def test_relay_unknown_parent(self):
        nack = await self.a.receive(self.signed("relay.msg"))
        self.assertEqual(nack.body["data"]["code"], "unknown_ref")
        self.assertEqual(self.one("SELECT rx_next FROM streams")["rx_next"], 2)

    async def test_f1_offline_inbox_upgrade(self):
        from kovan import depo
        from kovan.protokol import canonical

        record = self.signed(data={})
        nack = await self.a.receive(record)
        accepted = self.signed(seq=2, id=OTHER_ID, data=dict(DATA["msg"], thread=OTHER_ID))
        ack = await self.a.receive(accepted)
        root = self.a.store.root
        self.a.store.close()
        path = root / "var/lib/kovan/kovan.db"
        self.old_queues(path, canonical(record.body))
        with self.assertRaisesRegex(Fault, "schema"):
            Store.open(root, self.clock)
        depo.migrate_inbox(root)
        self.a = self.restart(self.a)
        self.assertEqual(await self.a.receive(record), nack)
        self.assertEqual(await self.a.receive(accepted), ack)
        self.assertIsNone(self.one("SELECT body FROM inbox WHERE seq=1")["body"])
        self.assertEqual(self.one("SELECT body FROM inbox WHERE seq=2")["body"], canonical(accepted.body))
        backup = path.with_name("kovan.db.pre-f1")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        db = sqlite3.connect(backup)
        try:
            self.assertEqual(db.execute("SELECT body FROM inbox WHERE seq=1").fetchone()[0],
                             canonical(record.body))
        finally:
            db.close()

    async def test_f1_rejected_body_omitted(self):
        record = self.signed(data=dict(DATA["msg"], text="x"*262145))
        nack = await self.a.receive(record)
        self.assertEqual(nack.body["data"]["code"], "too_large")
        row = self.one("SELECT * FROM inbox")
        self.assertIsNone(row["body"])
        self.assertEqual(row["digest"], reference(record.body)["digest"])
        self.assertEqual(len(row["sig"]), 64)
        self.a = self.restart(self.a)
        self.assertEqual(await self.a.receive(record), nack)
        self.assertEqual(self.one("SELECT rx_next FROM streams")["rx_next"], 2)

    async def test_f1_rejection_event_identifies_record(self):
        await self.a.receive(self.signed(data={}))
        self.assertEqual(self.one("SELECT kind,item_id FROM events"), dict(kind="fault", item_id=ID))

    async def test_gap_and_permanent_rejection(self):
        second = self.signed(id=OTHER_ID, seq=2, data=dict(DATA["msg"], thread=OTHER_ID))
        gap = await self.a.receive(second)
        self.assertEqual(gap.body["data"], dict(ref=reference(second.body), code="gap", expected=1))
        self.assertIsNone(self.one("SELECT * FROM inbox"))
        bad = self.signed(data=dict(DATA["msg"], text=""))
        nack = await self.a.receive(bad)
        self.assertEqual(nack.body["data"], dict(ref=reference(bad.body), code="schema", expected=2))
        self.assertEqual(nack, await self.a.receive(bad))
        self.assertEqual((await self.a.receive(second)).body["type"], "ack")
        self.assertEqual(self.one("SELECT rx_next FROM streams")["rx_next"], 3)

    async def test_policy_rejection_rolls_back_partial_effect(self):
        def reject(tx, body, effect):
            incoming(tx, body, effect)
            raise Fault("policy")
        self.a.apply_incoming = reject
        self.send()
        nack = await self.a.receive(self.b.next_record())
        self.assertIsNone(self.one("SELECT * FROM items"))
        self.assertEqual(nack.body["data"]["code"], "policy")
        self.b.confirm(nack)
        self.assertEqual(self.one("SELECT state FROM outbox", self.b)["state"], "rejected")

    async def test_busy_does_not_consume(self):
        def busy(*args):
            raise Fault("busy")
        self.a.apply_incoming = busy
        record = self.send()
        nack = await self.a.receive(self.b.next_record())
        self.assertEqual(nack.body["data"]["expected"], 1)
        self.b.confirm(nack)
        self.assertEqual(self.b.next_record(), record)
        self.assertIsNone(self.one("SELECT * FROM inbox"))
        self.a.apply_incoming = incoming
        self.b.confirm(await self.a.receive(record))
        self.assertIsNone(self.b.next_record())

    async def test_forged_ref(self):
        self.send()
        ack = await self.a.receive(self.b.next_record())
        ack.body["data"]["ref"]["digest"] = HEX
        with self.assertRaisesRegex(Fault, "conflict"):
            self.b.confirm(kripto.sign(self.server, ack.body))
        self.assertEqual(self.one("SELECT state FROM streams", self.b)["state"], "frozen")

    async def test_terminal_conflict(self):
        self.send()
        ack = await self.a.receive(self.b.next_record())
        self.b.confirm(ack)
        with self.assertRaisesRegex(Fault, "conflict"):
            self.b.confirm(kripto.sign(self.server, dict(ack.body, id=str(uuid4()))))
        self.assertEqual(self.one("SELECT state FROM streams", self.b)["state"], "frozen")

    async def test_gap_missing_from_sender(self):
        self.send()
        self.b.confirm(await self.a.receive(self.b.next_record()))
        self.send("tool.list", OTHER_ID)
        ref = reference(self.b.next_record().body)
        nack = kripto.sign(self.server, body("nack", src=self.server.kid, dst=self.client.kid,
                          data=dict(ref=ref, code="gap", expected=1)))
        with self.assertRaisesRegex(Fault, "desync"):
            self.b.confirm(nack)
        self.assertEqual(self.one("SELECT state FROM streams", self.b)["state"], "frozen")

    async def test_bad_signature_no_db_effect(self):
        record = self.signed()
        with self.assertRaisesRegex(Fault, "auth"):
            await self.a.receive(Record(record.body, self.signed(ts=1).sig))
        self.assertIsNone(self.one("SELECT * FROM inbox"))
        self.assertEqual(self.one("SELECT state FROM streams")["state"], "active")

    async def test_threads(self):
        await self.a.receive(self.signed())
        reply = dict(DATA["msg"], reply_to=ID)
        accepted = await self.a.receive(self.signed(seq=2, id=OTHER_ID, data=reply))
        self.assertEqual(accepted.body["type"], "ack")
        reply["subject"] = "Başka"
        refused = await self.a.receive(self.signed(seq=3, id=str(uuid4()), data=reply))
        self.assertEqual(refused.body["data"]["code"], "schema")
        self.assertEqual(self.one("SELECT count(*) AS n FROM messages")["n"], 2)

    async def test_reply_before_ack_requires_actual_send(self):
        def draft(tx):
            tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                          VALUES(?,?,'out','msg','draft',?,0,'human')""", (self.s, ID, ID))
            self.a.enqueue(tx, "msg", ID, DATA["msg"])
        self.a.store.write(draft)
        reply = dict(DATA["msg"], reply_to=ID)
        rejected = await self.a.receive(self.signed(id=OTHER_ID, data=reply))
        self.assertEqual(rejected.body["data"]["code"], "unknown_ref")
        self.a.next_record()
        accepted = await self.a.receive(self.signed(seq=2, id=str(uuid4()), data=reply))
        self.assertEqual(accepted.body["type"], "ack")
        self.assertEqual(self.one("SELECT count(*) AS n FROM threads")["n"], 1)

    async def test_corrupt_receipt_stops_startup(self):
        await self.a.receive(self.signed())
        self.a.store.write(lambda tx: tx.execute("UPDATE inbox SET receipt=?", (b"{}",)))
        with self.assertRaisesRegex(Fault, "desync"):
            self.restart(self.a)

    async def test_result_before_ack_preserves_completed(self):
        def call(tx):
            tx.execute("""INSERT INTO items(s,id,dir,type,state,created,origin)
                          VALUES(?,?,'out','tool.call','draft',0,'human')""", (self.s, ID))
            tx.execute("""INSERT INTO calls(s,id,name,rev,args,state)
                          VALUES(?,?,'saat',?,?,'queued')""", (self.s, ID, HEX, b"{}"))
            self.b.enqueue(tx, "tool.call", ID, DATA["tool.call"])
        self.b.store.write(call)
        ack = await self.a.receive(self.b.next_record())
        def completed(tx):
            tx.execute("UPDATE calls SET state='completed'", ())
            tx.execute("UPDATE items SET state='completed'", ())
        self.b.store.write(completed)
        self.b.confirm(ack)
        self.assertEqual(self.one("SELECT state FROM items", self.b)["state"], "completed")
        self.assertEqual(self.one("SELECT state FROM calls", self.b)["state"], "completed")
        self.assertEqual(self.one("SELECT state FROM outbox", self.b)["state"], "acked")
