import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from kovan.depo import Store, migrate_talimat, migrate_yerel
from kovan.sozlesme import Fault
from tests.destek import FakeClock, temp_root


class StoreTests(unittest.TestCase):
    def setUp(self):
        roots = temp_root()
        self.root = roots.__enter__()
        self.addCleanup(roots.__exit__, None, None, None)
        self.clock = FakeClock()
        self.path = self.root / "var/lib/kovan/kovan.db"
        self.store = Store.create(self.root, self.clock)
        self.addCleanup(self.store.close)

    def test_schema_and_permissions(self):
        def check(tx):
            for key, value in (("user_version", 1), ("journal_mode", "wal"),
                               ("foreign_keys", 1), ("synchronous", 2), ("busy_timeout", 5000)):
                self.assertEqual(next(iter(tx.one("PRAGMA " + key, ()).values())), value)
            tables = tx.all("SELECT name FROM sqlite_master WHERE type='table'", ())
            self.assertEqual({r["name"] for r in tables} - {"sqlite_sequence"}, set(
                "streams items drafts outbox inbox threads messages catalogs calls files "
                "auto_jobs auto_days auto_debits events notices audit meta "
                "thread_tokens auto_halts decisions".split()))
        self.store.write(check)
        for suffix in ("", "-wal", "-shm"):
            self.assertEqual(self.path.with_name("kovan.db"+suffix).stat().st_mode & 0o777, 0o600)

    def test_rollback_and_expired_tx(self):
        def fail(tx):
            self.assertEqual(tx.execute("INSERT INTO auto_days VALUES(?,0,0)", ("2026-01-01",)), 1)
            raise RuntimeError()
        with self.assertRaises(RuntimeError):
            self.store.write(fail)
        self.assertIsNone(self.store.write(lambda tx: tx.one("SELECT * FROM auto_days", ())))
        expired = self.store.write(lambda tx: tx)
        with self.assertRaisesRegex(Fault, "closed"):
            expired.all("SELECT 1", ())
        with self.assertRaisesRegex(Fault, "conflict"):
            self.store.write(lambda tx: self.store.query("status", {}))

    def test_serial_writes(self):
        self.store.write(lambda tx: tx.execute("INSERT INTO auto_days VALUES('2026-01-01',0,0)", ()))
        def inc(tx):
            n = tx.one("SELECT used FROM auto_days", ())["used"]
            return tx.execute("UPDATE auto_days SET used=?", (n+1,))
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(self.store.write, [inc]*64)), [1]*64)
        self.assertEqual(self.store.write(lambda tx: tx.one("SELECT used FROM auto_days", ())),
                         {"used": 64})

    def test_constraints(self):
        self.store.write(lambda tx: tx.execute(
            "INSERT INTO streams VALUES('s','a','b','server',1,1,'active',NULL,0)", ()))
        for sql in ("INSERT INTO streams VALUES('t','c','d','server',1,1,'active',NULL,0)",
                    "INSERT INTO events(s,kind,created) VALUES('missing','job',0)",
                    "INSERT INTO events(s,kind,created) VALUES('s','other',0)",
                    "INSERT INTO auto_days VALUES('2026-01-01',0,2)",
                    "UPDATE streams SET rx_next=0",
                    "INSERT INTO meta VALUES('secret','x')"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                self.store.write(lambda tx: tx.execute(sql, ()))

    def test_counter_hole_prevents_startup(self):
        self.store.write(lambda tx: tx.execute(
            "INSERT INTO streams VALUES('s','a','b','client',1,2,'active',NULL,0)", ()))
        self.store.close()
        with self.assertRaisesRegex(Fault, "desync"):
            Store.open(self.root, self.clock)

    def test_missing_and_newer_database(self):
        with self.assertRaisesRegex(Fault, "conflict"):
            Store.create(self.root, self.clock)
        self.store.write(lambda tx: tx.execute("PRAGMA user_version=2", ()))
        self.store.close()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(Fault, "schema"):
            Store.open(self.root, self.clock)
        self.assertEqual(self.path.read_bytes(), before)
        self.path.rename(self.path.with_suffix(".backup"))
        with self.assertRaisesRegex(Fault, "storage"):
            Store.open(self.root, self.clock)
        self.assertFalse(self.path.exists())

    def test_v11_offline_local_upgrade(self):
        """v1.0 (5146c08) DB'si: bildirimler korunur, yeni yerel tablolar eklenir."""
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
DROP TABLE thread_tokens; DROP TABLE auto_halts; DROP TABLE decisions; DROP TABLE notices;
CREATE TABLE notices (
    key TEXT NOT NULL PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('message','call','result','file','approval','limit','thread_limit')),
    item_n INTEGER REFERENCES items(n) ON DELETE RESTRICT, day TEXT,
    state TEXT NOT NULL CHECK(state IN ('pending','sent','failed')),
    tries INTEGER NOT NULL CHECK(tries >= 0), retry_at INTEGER NOT NULL
);
CREATE INDEX notices_retry ON notices(state,retry_at);
INSERT INTO streams VALUES('s','a','b','client',1,1,'active',NULL,0);
INSERT INTO items(n,s,id,dir,type,state,thread,created,origin)
    VALUES(5,'s','m','in','msg','accepted','m',0,'peer');
INSERT INTO notices VALUES('message:m','message',5,NULL,'failed',4,0);
INSERT INTO notices VALUES('limit:2026-01-01','limit',NULL,'2026-01-01','pending',1,9);
""")
        with self.assertRaises(Fault) as caught:
            Store.open(self.root, self.clock)
        self.assertEqual((caught.exception.code, caught.exception.field), ("schema", "notices"))
        backup = self.path.with_name("kovan.db.pre-v11")
        with patch("kovan.depo._upgrade_local", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                migrate_yerel(self.root)
        original = backup.read_bytes()
        migrate_yerel(self.root)
        self.assertEqual(len(list(backup.parent.glob("kovan.db.pre-v11.*"))), 1)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with closing(Store.open(self.root, self.clock)) as store:
            def verify(tx):
                self.assertEqual(tx.all("SELECT key,kind,item_n,day,state,tries,retry_at,reason,"
                                        "open_count FROM notices ORDER BY key", ()), [
                    dict(key="limit:2026-01-01", kind="limit", item_n=None, day="2026-01-01",
                         state="pending", tries=1, retry_at=9, reason=None, open_count=None),
                    dict(key="message:m", kind="message", item_n=5, day=None, state="failed",
                         tries=4, retry_at=0, reason=None, open_count=None)])
                tx.execute("""INSERT INTO notices(key,kind,item_n,state,tries,retry_at,reason,
                              open_count) VALUES('d','thread_done',5,'pending',0,0,'sure',0)""", ())
                for sql in ("""INSERT INTO notices(key,kind,item_n,state,tries,retry_at)
                               VALUES('x','thread_done',5,'pending',0,0)""",
                            """INSERT INTO notices(key,kind,item_n,state,tries,retry_at,reason,
                               open_count) VALUES('y','message',5,'pending',0,0,'tur',1)"""):
                    with self.assertRaises(sqlite3.IntegrityError):
                        tx.execute(sql, ())
                self.assertFalse(tx.all("PRAGMA foreign_key_check", ()))
            store.write(verify)
        # Tekrar çalıştırma yedeğin üzerine yazmaz ve şemayı değiştirmez.
        migrate_yerel(self.root)
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(len(list(backup.parent.glob("kovan.db.pre-v11.*"))), 1)

    def test_offline_instruction_upgrade(self):
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            items = db.execute("SELECT sql FROM sqlite_master WHERE name='items'").fetchone()[0]
            db.execute("DROP TABLE auto_jobs")
            db.execute("DROP TABLE items")
            db.execute(items.replace("'relay.msg',", ""))
            db.executescript("""
CREATE TABLE auto_jobs (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, trigger_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','running','done','skipped','failed')),
    lease TEXT, uid INTEGER, started INTEGER, policy_rev TEXT NOT NULL, catalog_rev TEXT,
    action_id TEXT, reason TEXT, created INTEGER NOT NULL, PRIMARY KEY(s,trigger_id),
    UNIQUE(s,action_id), FOREIGN KEY(s,trigger_id) REFERENCES items(s,id) ON DELETE RESTRICT
);
INSERT INTO streams VALUES('s','a','b','client',1,1,'active',NULL,0);
INSERT INTO items(n,s,id,dir,type,state,thread,created,origin)
    VALUES(8,'s','m','in','msg','accepted','m',0,'peer');
INSERT INTO threads VALUES('s','m','Konu',0);
INSERT INTO messages VALUES('s','m','m',NULL,'İleti');
INSERT INTO auto_jobs(s,trigger_id,state,policy_rev,created) VALUES('s','m','pending','rev',0);
UPDATE sqlite_sequence SET seq=12 WHERE name='items';
""")
        with self.assertRaisesRegex(Fault, "schema"):
            Store.open(self.root, self.clock)
        migrate_talimat(self.root)
        backup = self.path.with_name("kovan.db.pre-t4")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT trigger_id FROM auto_jobs").fetchone(), ("m",))
        with closing(Store.open(self.root, self.clock)) as store:
            def verify(tx):
                self.assertEqual(tx.one("SELECT job_id,kind,state FROM auto_jobs", ()),
                                 dict(job_id="m", kind="auto", state="pending"))
                self.assertEqual(tx.one("SELECT n,text FROM items JOIN messages USING(s,id)", ()),
                                 dict(n=8, text="İleti"))
                tx.execute("""INSERT INTO items(s,id,dir,type,state,created,origin)
                           VALUES('s','r','in','relay.msg','accepted',0,'peer')""", ())
                self.assertEqual(tx.one("SELECT n FROM items WHERE id='r'", ()), dict(n=13))
                self.assertFalse(tx.all("PRAGMA foreign_key_check", ()))
            store.write(verify)
