import asyncio
import hashlib
import os
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from kovan import dosya, kripto
from kovan.sozlesme import Fault
from tests.destek import DATA, HEX, ID, OTHER_ID
from tests.test_teslim import Pair


async def blocks(raw):
    for start in range(0, len(raw), 65536):
        yield raw[start:start+65536]


def crash(*args):
    raise RuntimeError()


class FileTests(Pair):
    def setUp(self):
        super().setUp()
        self.out = self.b.store.root / "var/lib/kovan/giden"
        self.dest = self.a.store.root / "var/lib/kovan/gelen"
        self.part = self.dest / (ID + ".part")
        self.final = self.dest / (ID + ".bin")

    async def stage(self, raw, **changes):
        meta = {"name": "deneme.bin", "size": len(raw), "id": ID, **changes}
        with dosya.bind(self.b.store, self.cfg):
            return await dosya.stage(blocks(raw), meta)

    async def offer(self, raw):
        data = (await self.stage(raw))["data"]
        def enqueue(tx):
            tx.execute("""INSERT INTO items(s,id,dir,type,state,created,origin)
                          VALUES(?,?,'out','file.offer','draft',0,'human')""", (self.s, ID))
            tx.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,0,'staged',NULL,0)",
                       (self.s, ID, data["name"], data["mime"], data["kind"], len(raw),
                        data["chunk"], data["sha256"]))
            self.b.enqueue(tx, "file.offer", ID, data)
        self.b.store.write(enqueue)
        await self.pass_step("file.offer", 0)

    async def pass_step(self, kind, offset):
        step = self.b.next_record()
        self.assertEqual(step.body["type"], kind)
        ack = await self.a.receive(step)
        self.assertEqual(ack.body["type"], "file.ack")
        self.assertEqual(ack.body["data"]["next"], offset)
        self.assertEqual(ack.body["data"]["complete"], kind == "file.done")
        self.b.confirm(ack)
        self.b.confirm(ack)

    async def test_f1_shebang_beats_mp4(self):
        for name, raw, kind in (("clip.mp4", b"#!xxftypisom", "code"),
                                ("clip.mp4", b"xxxxftypisom", "file"),
                                ("clip.py", b"xxxxftypisom", "code")):
            self.assertEqual((await self.stage(raw, id=str(uuid4()), name=name))["data"]["kind"], kind)

    async def test_f1_parallel_reservations(self):
        started = asyncio.Event()

        async def waiting():
            started.set()
            await asyncio.Event().wait()
            yield b"x"

        space = SimpleNamespace(f_bavail=65, f_frsize=1 << 20)
        with patch("os.fstatvfs", return_value=space), dosya.bind(self.b.store, self.cfg):
            task = asyncio.create_task(dosya.stage(waiting(), dict(name="x", size=1 << 20)))
            try:
                await asyncio.wait_for(started.wait(), 2)
                with self.assertRaisesRegex(Fault, "storage"):
                    await self.stage(b"x")
                offer = self.a._sign("file.offer", DATA["file.offer"], 1, OTHER_ID)
                self.assertEqual((await self.b.receive(offer)).body["data"]["code"], "storage")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            with self.assertRaisesRegex(Fault, "hash_mismatch"):
                await self.stage(b"x", size=1 << 20)
            await self.stage(b"x" * (1 << 20))
            await self.stage(b"x", id=OTHER_ID)

    async def test_f1_changed_next_chunk(self):
        await self.offer(b"x"*65537)
        first = self.b.next_record()
        receipt = await self.a.receive(first)
        for restart in (False, True):
            if restart:
                self.b = self.restart(self.b)
            with (self.out / ID).open("r+b") as f:
                f.seek(65536)
                f.write(b"y")
            with patch.object(self.b, "_sign", wraps=self.b._sign) as sign:
                with self.assertRaisesRegex(Fault, "hash_mismatch"):
                    self.b.confirm(receipt)
                sign.assert_not_called()
            self.assertEqual(self.b.next_record(), first)
            (self.out / ID).write_bytes(b"x"*65537)
        self.b.confirm(receipt)
        self.assertEqual(self.b.next_record().body["data"]["bytes"], "eA")

    async def test_f1_offer_reference_before_disk(self):
        bad = dict(DATA["file.offer"], thread=OTHER_ID)
        with patch.object(dosya, "prepare", wraps=dosya.prepare) as prepare:
            nack = await self.a.receive(self.signed("file.offer", id=ID, data=bad))
            self.assertEqual(nack.body["data"]["code"], "unknown_ref")
            prepare.assert_not_called()
        self.assertFalse(self.part.exists())

    async def test_f1_late_offer_rejection(self):
        record = self.signed("file.offer", id=ID)
        with patch.object(self.a, "apply_incoming", side_effect=Fault("policy")):
            nack = await self.a.receive(record)
        self.assertEqual(nack.body["data"]["code"], "policy")
        self.assertFalse(self.part.exists())
        self.assertEqual(await self.a.receive(record), nack)

    async def test_f1_recovery_pages(self):
        from kovan.depo import _Tx
        for seq in range(1, 131):
            record = self.signed("file.offer", id=str(uuid4()), seq=seq,
                                 data=dict(DATA["file.offer"], size=0))
            self.assertEqual((await self.a.receive(record)).body["type"], "file.ack")
        original = _Tx.all
        sizes = []

        def traced(tx, sql, params):
            rows = original(tx, sql, params)
            sizes.append(len(rows))
            return rows

        with patch.object(_Tx, "all", traced), patch("os.listdir", side_effect=AssertionError):
            self.a.recover()
        self.assertLessEqual(max(sizes), 128)
        self.assertEqual(len(list(self.dest.glob("*.part"))), 130)

    async def test_stage_boundaries_and_orphans(self):
        for n in (0, 1, 65535, 65536, 65537, 1048576):
            with self.subTest(n=n):
                raw = b"x"*n
                staged = await self.stage(raw, id=str(uuid4()))
                path = self.out / staged["id"]
                self.assertEqual(staged["data"]["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                dosya.verify_stage(self.b.store.root, staged["id"], staged["data"])
        self.b.recover()
        self.assertEqual(len(list(self.out.glob("*.orphan"))), 6)
        with self.assertRaisesRegex(Fault, "too_large"):
            await self.stage(b"x"*1048577)

    async def test_no_partial_publication(self):
        for changes in ({"name": "../x"}, {"name": "/x"}, {"id": "../x"},
                        {"size": 1}, {"size": 3}, {"sha256": HEX}):
            with self.subTest(changes=changes), self.assertRaises(Fault):
                await self.stage(b"ab", **changes)
        self.assertEqual(list(self.out.iterdir()), [])
        with patch("os.fsync", side_effect=OSError()), self.assertRaisesRegex(Fault, "storage"):
            await self.stage(b"ab")
        self.assertEqual(list(self.out.iterdir()), [])

    async def test_media_and_collision(self):
        data = (await self.stage(b"GIF89a", name="demo.gif"))["data"]
        self.assertEqual(data["kind"], "file")
        with self.assertRaisesRegex(Fault, "conflict"):
            await self.stage(b"replacement")
        self.assertEqual((self.out / ID).read_bytes(), b"GIF89a")
        (self.out / ID).write_bytes(b"GIF89b")
        with self.assertRaisesRegex(Fault, "hash_mismatch"):
            dosya.verify_stage(self.b.store.root, ID, data)
        for raw, force in ((b"GIF89a", True), (b"#!/abc", False)):
            staged = await self.stage(raw, id=str(uuid4()), name="demo.gif", kod=force)
            self.assertEqual(staged["data"]["kind"], "code")

    async def test_zero_bytes(self):
        await self.offer(b"")
        self.assertTrue(self.part.exists())
        await self.pass_step("file.done", 0)
        self.assertIsNone(self.b.next_record())
        self.assertEqual(self.final.read_bytes(), b"")
        self.assertFalse(self.part.exists())

    async def test_multichunk_resume_and_lost_final_ack(self):
        raw = os.urandom(65537)
        await self.offer(raw)
        self.assertEqual(self.part.stat().st_mode & 0o777, 0o600)
        step = self.b.next_record()
        ack = await self.a.receive(step)
        self.assertIsNone(self.one("SELECT body FROM inbox WHERE seq=2")["body"])
        self.assertTrue(self.one("SELECT body FROM outbox WHERE seq=2", self.b)["body"])
        self.a, self.b = self.restart(self.a), self.restart(self.b)
        self.assertEqual(await self.a.receive(self.b.next_record()), ack)
        self.b.confirm(ack)
        self.assertIsNone(self.one("SELECT body FROM outbox WHERE seq=2", self.b)["body"])
        await self.pass_step("file.chunk", len(raw))
        done = self.b.next_record()
        terminal = await self.a.receive(done)
        self.assertTrue(terminal.body["data"]["complete"])
        self.assertTrue((self.out / ID).exists())
        self.a = self.restart(self.a)
        self.assertEqual(terminal, await self.a.receive(done))
        self.b.confirm(terminal)
        self.assertIsNone(self.b.next_record())
        self.assertEqual(self.final.read_bytes(), raw)
        for side in (self.a, self.b):
            self.assertEqual(self.one("SELECT state,next FROM files", side),
                             {"state": "complete", "next": len(raw)})

    async def test_crash_after_fdatasync_and_rename(self):
        raw = b"kalici"
        await self.offer(raw)
        step = self.b.next_record()
        with patch.object(self.a, "apply_incoming", crash), self.assertRaises(RuntimeError):
            await self.a.receive(step)
        self.assertEqual(self.part.read_bytes(), raw)
        self.assertEqual(self.one("SELECT next FROM files")["next"], 0)
        self.a = self.restart(self.a)
        self.assertEqual(self.part.stat().st_size, 0)
        await self.pass_step("file.chunk", len(raw))
        done = self.b.next_record()
        with patch.object(self.a, "apply_incoming", crash), self.assertRaises(RuntimeError):
            await self.a.receive(done)
        self.assertTrue(self.final.exists())
        self.assertFalse(self.part.exists())
        self.a = self.restart(self.a)
        self.assertEqual(self.part.read_bytes(), raw)
        self.assertFalse(self.final.exists())
        await self.pass_step("file.done", len(raw))
        self.assertEqual(self.final.read_bytes(), raw)

    async def test_short_or_missing_part_stops(self):
        await self.offer(b"abc")
        await self.pass_step("file.chunk", 3)
        self.part.write_bytes(b"x")
        with self.assertRaisesRegex(Fault, "desync"):
            self.a.recover()
        self.assertEqual(self.part.read_bytes(), b"x")
        self.part.unlink()
        with self.assertRaisesRegex(Fault, "desync"):
            self.a.recover()

    async def test_two_names_stop(self):
        await self.offer(b"")
        self.final.touch(mode=0o600)
        with self.assertRaisesRegex(Fault, "desync"):
            self.a.recover()
        self.assertTrue(self.part.exists() and self.final.exists())

    async def test_broken_chunk(self):
        await self.offer(b"abc")
        step = self.b.next_record()
        step.body["data"]["sha256"] = HEX
        bad = kripto.sign(self.client, step.body)
        nack = await self.a.receive(bad)
        self.assertEqual(nack.body["data"]["code"], "hash_mismatch")
        self.assertEqual(self.one("SELECT state FROM files")["state"], "failed")
        self.assertEqual(self.part.stat().st_size, 0)
        self.assertEqual(nack, await self.a.receive(bad))

    async def test_bad_offset(self):
        await self.offer(b"abc")
        step = self.b.next_record()
        step.body["data"]["offset"] = 2
        nack = await self.a.receive(kripto.sign(self.client, step.body))
        self.assertEqual(nack.body["data"]["code"], "bad_offset")
        self.assertEqual(self.part.stat().st_size, 0)

    async def test_final_hash_mismatch(self):
        await self.offer(b"abc")
        await self.pass_step("file.chunk", 3)
        self.part.write_bytes(b"bad")
        nack = await self.a.receive(self.b.next_record())
        self.assertEqual(nack.body["data"]["code"], "hash_mismatch")
        self.b.confirm(nack)
        for side in (self.a, self.b):
            self.assertEqual(self.one("SELECT state FROM files", side)["state"], "failed")
        self.assertFalse(self.final.exists())
        self.assertIsNone(self.b.next_record())

    async def test_sync_failure_is_retryable(self):
        await self.offer(b"x")
        with patch("os.fdatasync", side_effect=OSError()):
            nack = await self.a.receive(self.b.next_record())
        self.assertEqual(nack.body["data"]["code"], "storage")
        self.assertEqual(self.one("SELECT next FROM files")["next"], 0)
        self.assertEqual(self.one("SELECT rx_next FROM streams")["rx_next"], 2)
        self.b.confirm(nack)
        await self.pass_step("file.chunk", 1)
        await self.pass_step("file.done", 1)

    async def test_quota_and_reserved_space(self):
        data = dict(DATA["file.offer"], size=1048577)
        nack = await self.a.receive(self.signed("file.offer", id=ID, data=data))
        self.assertEqual(nack.body["data"]["code"], "too_large")
        self.assertFalse(self.part.exists())
        data["size"] = 1048576
        space = SimpleNamespace(f_bavail=65, f_frsize=1048576)
        with patch("os.fstatvfs", return_value=space):
            ack = await self.a.receive(self.signed("file.offer", id=OTHER_ID, seq=2, data=data))
            self.assertEqual(ack.body["type"], "file.ack")
            nack = await self.a.receive(self.signed("file.offer", id=str(uuid4()), seq=3))
            self.assertEqual(nack.body["data"]["code"], "storage")
            self.assertEqual(nack.body["data"]["expected"], 3)
            self.assertEqual(self.one("SELECT rx_next FROM streams")["rx_next"], 3)

    async def test_symlink_part_and_directory(self):
        target = self.dest / "untouched"
        target.write_bytes(b"x")
        self.part.symlink_to(target)
        ack = await self.a.receive(self.signed("file.offer", id=ID))
        self.assertEqual(ack.body["data"]["code"], "storage")
        self.assertEqual(target.read_bytes(), b"x")
        self.out.rename(self.out.with_name("hidden"))
        self.out.symlink_to(self.out.with_name("hidden"))
        with self.assertRaisesRegex(Fault, "storage"):
            await self.stage(b"x")

    async def test_ack_and_following_step_rollback_together(self):
        await self.offer(b"abc")
        step = self.b.next_record()
        ack = await self.a.receive(step)
        with patch.object(self.b, "enqueue", side_effect=RuntimeError()), self.assertRaises(RuntimeError):
            self.b.confirm(ack)
        self.b = self.restart(self.b)
        self.assertEqual(self.b.next_record(), step)
        self.assertEqual(self.one("SELECT next FROM files", self.b)["next"], 0)
        self.assertEqual(self.one("SELECT tx_next FROM streams", self.b)["tx_next"], 3)
        self.b.confirm(ack)
        await self.pass_step("file.done", 3)

    async def test_wrong_next_freezes_stream(self):
        await self.offer(b"abc")
        ack = await self.a.receive(self.b.next_record())
        ack.body["data"]["next"] = 2
        with self.assertRaisesRegex(Fault, "conflict"):
            self.b.confirm(kripto.sign(self.server, ack.body))
        self.assertEqual(self.one("SELECT state FROM streams", self.b)["state"], "frozen")
        self.assertEqual(self.one("SELECT next FROM files", self.b)["next"], 0)

    async def test_interleaved_message_precedes_next_chunk(self):
        await self.offer(b"z"*65537)
        first = self.b.next_record()
        self.send("msg", OTHER_ID, dict(DATA["msg"], thread=OTHER_ID))
        self.b.confirm(await self.a.receive(first))
        msg = self.b.next_record()
        self.assertEqual(msg.body["type"], "msg")
        self.b.confirm(await self.a.receive(msg))
        await self.pass_step("file.chunk", 65537)
        await self.pass_step("file.done", 65537)
