import asyncio
import http.client
import json
import os
import sqlite3
import ssl
import threading
import unittest
from unittest.mock import patch

from kovan import ayar, telegram
from kovan.sozlesme import Config, Context, Fault
from tests.destek import FakeClock, identities, temp_root

TOKEN = "123:PRIVATE_TOKEN"
CHAT = "-98642"


class Store:
    """Sadece bildirim işçisinin kullandığı Tx yüzeyi."""

    @classmethod
    def open(cls, root, clock):
        return cls()

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE items(n,s,id);
            INSERT INTO items VALUES(21,'s','2471a600-0000-4000-8000-000000000001'),(22,'s','00abcd00-0000-4000-8000-000000000002');
            CREATE TABLE notices(key,kind,item_n,day,state,tries,retry_at,reason,open_count);
            CREATE TABLE auto_days(day,used);
            INSERT INTO auto_days VALUES ('2026-01-01',100);
            INSERT INTO notices(key,kind,item_n,day,state,tries,retry_at)
                VALUES ('one','message',21,NULL,'pending',0,0);
        """)

    def write(self, fn):
        with self.db:
            return fn(self)

    def query(self, op, args):
        raise AssertionError(op)

    def one(self, sql, params):
        row = self.db.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql, params):
        return [dict(row) for row in self.db.execute(sql, params)]

    def execute(self, sql, params):
        return self.db.execute(sql, params).rowcount

    def state(self):
        return tuple(self.db.execute("SELECT state,tries,retry_at FROM notices").fetchone())


class HTTP:
    def __init__(self):
        self.calls = []
        self.status = 200
        self.body = b'{"ok":true}'
        self.error = None
        self.closed = 0

    def __call__(self, host, *, timeout, context):
        self.host, self.timeout, self.context = host, timeout, context
        return self

    def connect(self):
        pass

    def set_debuglevel(self, level):
        self.debuglevel = level

    def request(self, method, path, body, headers):
        self.calls.append((method, path, json.loads(body), headers))
        if self.error:
            raise self.error

    def getresponse(self):
        return self

    def read(self, limit):
        return self.body[:limit]

    def close(self):
        self.closed += 1


class Notices(unittest.TestCase):
    def test_allowlist(self):
        for kind, label in (("message", "mesaj"), ("call", "araç"), ("result", "sonuç"),
                            ("file", "dosya"), ("approval", "onay")):
            self.assertEqual(telegram.format_notice(kind, 72, None), f"Kovan #72 · {label}")
        self.assertEqual(telegram.format_notice("limit", 110, 90), "Kovan · sınır 110/90")

    def test_reject_free_text_and_coercion(self):
        for args in [(TOKEN, 1, None), ("message", True, None), ("message", -1, None),
                     ("file", TOKEN, None), ("call", 0, None), ("result", 1, 10),
                     ("limit", 1, None), ("limit", 1, True), ("limit", 1, TOKEN),
                     ("limit", 1, 0), ("limit", 1, 100001), ([], 1, None)]:
            with self.assertRaises(Fault) as caught:
                telegram.format_notice(*args)
            self.assertNotIn(TOKEN, repr(caught.exception))


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        roots = temp_root()
        root = roots.__enter__()
        self.addCleanup(roots.__exit__, None, None, None)
        self.file = root / "etc/kovan/telegram.json"
        self.file.write_text(json.dumps({"bot_token": TOKEN, "chat_id": CHAT}))
        self.file.chmod(0o600)
        self.clock = FakeClock()
        self.store = Store.open(root, self.clock)
        self.addCleanup(self.store.db.close)
        self.http = HTTP()
        for mock in (patch.object(ayar.SYSTEM, "strict", False),
                     patch.object(http.client, "HTTPSConnection", self.http)):
            mock.start()
            self.addCleanup(mock.stop)
        cfg = Config({"telegram": {"acik": True}, "otomatik": {"gunluk_sinir": 100}}, "rev")
        self.ctx = Context("server", root, self.clock, cfg, identities()[0], None,
                           self.store, None, asyncio.Event(), asyncio.Event())

    async def test_post_only_and_no_repeat(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://invalid:1"}):
            self.assertTrue(await telegram._once(self.ctx))
        self.assertFalse(await telegram._once(self.ctx))
        self.assertEqual(self.store.state(), ("sent", 1, 0))
        self.assertEqual(self.http.calls, [
            ("POST", f"/bot{TOKEN}/sendMessage", {"chat_id": CHAT, "text": "Kovan #21 · mesaj · 2471a6"},
             {"Content-Type": "application/json"})])
        self.assertEqual((self.http.host, self.http.timeout), ("api.telegram.org", 5))
        self.assertEqual(self.http.debuglevel, 0)
        self.assertTrue(self.http.context.check_hostname)
        self.assertEqual(self.http.context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.http.closed, 1)

    async def test_peer_retry_never_falls_back_to_owner(self):
        self.store.execute("UPDATE notices SET key='peer:message:one'", ())
        self.file.write_text(json.dumps(dict(bot_token=TOKEN, chat_id=CHAT, es_chat_id="-123")))
        self.http.status = 429
        await telegram._once(self.ctx)
        self.assertEqual(self.store.state(), ("pending", 1, self.clock.wall_ms() + 5000))
        self.assertEqual(self.http.calls[0][2], dict(chat_id="-123", text="Kovan #21 · mesaj · 2471a6"))
        self.file.write_text(json.dumps(dict(bot_token=TOKEN, chat_id=CHAT)))
        self.clock.advance(5)
        await telegram._once(self.ctx)
        self.assertEqual(self.store.state(), ("failed", 2, 0))
        self.assertEqual(len(self.http.calls), 1)

    async def test_content_fields_and_retry_after_disable(self):
        self.ctx.cfg.raw["telegram"]["icerik"] = True
        self.store.db.executescript("""
            CREATE TABLE calls(s,id,name,args,result);
            CREATE TABLE files(s,id,name,size);
            INSERT INTO files VALUES('s','00abcd00-0000-4000-8000-000000000002','ö.txt',123);
        """)
        result = telegram.canonical(dict(status="failed", exit=7, stdout="a\x00b", stderr="özel"))
        self.store.execute("INSERT INTO calls VALUES('s','2471a600-0000-4000-8000-000000000001','saat',?,?)",
                           (b'{"format":"%H"}', result))
        for kind, n, expected in [
                ("call", 21, 'araç · 2471a6\nsaat\n{"format":"%H"}'),
                ("result", 21, "sonuç · 2471a6\nfailed · çıkış 7\nab"),
                ("approval", 21, "onay · 2471a6"),
                ("file", 22, "dosya · 00abcd\nö.txt · 123 bayt")]:
            self.store.execute("UPDATE notices SET kind=?,item_n=?,state='pending',tries=0", (kind, n))
            self.http.status = 429 if kind == "file" else 200
            await telegram._once(self.ctx)
            self.assertEqual(self.http.calls[-1][2]["text"], f"Kovan #{n} · {expected}")
        self.clock.advance(5)
        self.ctx.cfg.raw["telegram"]["icerik"] = False
        self.http.status = 200
        await telegram._once(self.ctx)
        self.assertEqual(self.http.calls[-1][2]["text"], "Kovan #22 · dosya · 00abcd")

    async def test_peer_excludes_local_notices(self):
        self.file.write_text(json.dumps(dict(bot_token=TOKEN, chat_id=CHAT, es_chat_id="123")))
        for kind in ("approval", "limit", "thread_limit"):
            self.store.execute("""UPDATE notices SET key='peer:one', kind=?, day='2026-01-01',
                               state='pending'""", (kind,))
            await telegram._once(self.ctx)
            self.assertEqual(self.store.state()[0], "failed")
        self.assertFalse(self.http.calls)

    async def test_limit_from_day(self):
        self.store.execute("UPDATE notices SET kind='limit', item_n=NULL, day='2026-01-01'", ())
        await telegram._once(self.ctx)
        self.assertEqual(self.http.calls[0][2]["text"], "Kovan · sınır 100/100")

    async def test_persisted_delays_then_failed(self):
        for attempt, (status, delay) in enumerate(((429, 5), (500, 30), (503, 300)), 1):
            self.http.status = status
            await telegram._once(self.ctx)
            self.assertEqual(self.store.state(),
                             ("pending", attempt, self.clock.wall_ms() + delay * 1000))
            self.clock.advance(delay - 0.001)
            self.assertFalse(await telegram._once(self.ctx))
            self.clock.advance(0.001)
        self.http.error = TimeoutError(TOKEN)
        await telegram._once(self.ctx)
        self.assertEqual(self.store.state(), ("failed", 4, 0))
        self.clock.advance(9999)
        self.assertFalse(await telegram._once(self.ctx))
        self.assertEqual(self.http.closed, 4)

    async def test_no_redirect_or_permanent_retry(self):
        for status in (301, 302, 307, 308, 400, 401, 403):
            self.store.execute("UPDATE notices SET state='pending', tries=0", ())
            self.http.status = status
            await telegram._once(self.ctx)
            self.assertEqual(self.store.state(), ("failed", 1, 0))
        self.assertEqual(len(self.http.calls), 7)

    async def test_total_timeout_with_stalled_http(self):
        release = threading.Event()
        def stalled():
            release.wait(2)
            return self.http
        self.http.getresponse = stalled
        try:
            with patch.object(telegram, "_TIMEOUT", 0.2):
                await asyncio.wait_for(telegram._once(self.ctx), 1)
            self.assertEqual(len(self.http.calls), 1)
            self.assertEqual(self.store.state(), ("pending", 1, self.clock.wall_ms() + 5000))
        finally:
            release.set()

    async def test_no_exception_or_log_leak(self):
        for error, state in ((TimeoutError(TOKEN), "pending"), (ConnectionError(TOKEN), "pending"),
                             (http.client.BadStatusLine(TOKEN), "pending"), (ValueError(TOKEN), "failed")):
            self.store.execute("UPDATE notices SET state='pending', tries=0, retry_at=0", ())
            self.http.error = error
            with self.assertNoLogs(level="DEBUG"):
                result = await telegram._once(self.ctx)
            self.assertEqual(self.store.state()[0], state)
            for text in (repr(result), repr(self.ctx), repr(self.store.state()), repr(self.http)):
                self.assertNotIn(TOKEN, text)
                self.assertNotIn(CHAT, text)

    async def test_bad_secrets_and_bad_kind_never_post(self):
        for token, chat in ((TOKEN + "/getUpdates", CHAT), ("a" * 257, CHAT),
                            (TOKEN, "0"), (TOKEN, "@chat"), (TOKEN, "1\n")):
            self.store.execute("UPDATE notices SET state='pending'", ())
            self.file.write_text(json.dumps({"bot_token": token, "chat_id": chat}))
            await telegram._once(self.ctx)
            self.assertEqual(self.store.state()[0], "failed")
        self.store.execute("UPDATE notices SET state='pending', kind=?", (TOKEN,))
        await telegram._once(self.ctx)
        self.assertFalse(self.http.calls)

    async def test_worker_and_disabled(self):
        self.ctx.cfg.raw["telegram"]["acik"] = False
        task = asyncio.create_task(telegram.deliver(self.ctx))
        await asyncio.sleep(0)
        self.ctx.stop.set()
        await task
        self.assertFalse(self.http.calls)
        self.ctx.stop.clear()
        self.ctx.cfg.raw["telegram"]["acik"] = True
        task = asyncio.create_task(telegram.deliver(self.ctx))
        async def sent():
            while self.store.state()[0] != "sent":
                await asyncio.sleep(0.005)
        try:
            await asyncio.wait_for(sent(), 2)
        finally:
            self.ctx.stop.set()
            await task
        self.assertEqual(len(self.http.calls), 1)
