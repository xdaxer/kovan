import asyncio
import hashlib
import os
import signal
import socket
import unittest
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kovan import ayar
from kovan.kripto import public
from kovan.protokol import canonical, decode
from kovan.sozlesme import AUTH, Config, Fault, Peer
from tests.destek import identities, temp_root

EXAMPLE = Path(__file__).resolve().parents[1] / "ornek-ayarlar.json"


class Accounts:
    strict = False

    def __init__(self):
        self.users = {}
        self.members = {}
        for uid, name in enumerate(("root", "kovand", "kovan-arac", "ajan", "owner", "runner", "other")):
            self.users[name] = SimpleNamespace(pw_uid=uid, pw_gid=uid+10, pw_name=name)
            self.members[name] = [uid+10, 50]
        self.members["owner"].append(51)

    def by_uid(self, uid):
        return {user.pw_uid: user for user in self.users.values()}[uid]

    def by_name(self, name):
        return self.users[name]

    def gid(self, name):
        return {"kovan-istemci": 50, "kovan-sahip": 51}[name]

    def groups(self, name, gid):
        return self.members[name]


class SettingsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        context = temp_root()
        self.root = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.system = Accounts()
        fake = patch.object(ayar, "SYSTEM", self.system)
        fake.start()
        self.addCleanup(fake.stop)
        self.path = self.root / "etc/kovan/ayarlar.json"
        self.cat = self.path.with_name("araclar.json")
        self.cat.write_bytes(canonical({"surum": 1, "araclar": []}))
        self.cat.chmod(0o640)
        self.raw = decode(EXAMPLE.read_bytes(), 65536, strict=False)
        self.raw["es"]["url"] = "wss://127.0.0.1/ws"
        self.write(self.raw)

    def write(self, doc):
        candidate = self.path.with_suffix(".new")
        candidate.write_bytes(canonical(doc))
        candidate.chmod(0o640)
        candidate.replace(self.path)

    def load(self):
        return ayar.load(self.root)

    def test_example_and_revision(self):
        block = EXAMPLE.with_name("TASARIM.md").read_bytes().split(b"### 7.1 ")[1]
        original = block.split(b"```json\n")[1].split(b"```")[0]
        self.assertEqual(EXAMPLE.read_bytes(), original)
        self.assertEqual(self.raw["telegram"], dict(acik=False, icerik=False, es_aktarim=False))
        self.assertEqual(self.raw["otomatik"]["konu_tur_siniri"], 10)
        self.assertIsNone(self.raw["otomatik"]["kasa"])
        cfg = self.load()
        self.assertEqual(cfg, Config(self.raw, hashlib.sha256(canonical(self.raw)).hexdigest()))
        self.assertIsNone(ayar.remote(cfg.raw["es"]))
        self.path.write_bytes(b"\n" + canonical(self.raw))
        self.assertEqual(cfg.rev, self.load().rev)
        self.raw["dosya"]["parca_kib"] = 64
        self.write(self.raw)
        self.assertNotEqual(cfg.rev, self.load().rev)

    def test_closed_schema(self):
        for key, values in {
            "surum": [True, 2], "ad": [" ", "Ajan B", "ö"*33, "a\n"],
            "dinle.port": [1023, 65536, "8765", True], "dinle.adres": ["0.0.0.0"],
            "dinle.yol": ["/"], "es.ed_public": ["abc"],
            "es.url": ["ws://a/ws", "wss:///ws", "wss://u@a/ws", "wss://a/ws?",
                       "wss://a/ws#x", "wss://a:0/ws", "wss://a:65536/ws", "wss://a/x",
                       "wss://[x/ws", "wss://a\n/ws", "wss://a b/ws", "wss://[::1]evil/ws"],
            "yerel.ajan": ["root", "kovand", "kovan-arac", "missing", 1, "owner"],
            "onay_kipi": ["sahip-hesabi", "yanlis"], "otomatik.acik": [1, True],
            "otomatik.gunluk_sinir": [0, 100001, True], "otomatik.izinler.kod": [0, "false"],
            "otomatik.konu_tur_siniri": [-1, 1001, True, None],
            "telegram.icerik": [1, "true", None], "telegram.es_aktarim": [0, "false", None],
            "otomatik.model": ["", "-x", "ç", "a"*81, "x/y"], "telegram.acik": [0],
            "dosya.azami_mib": [0, 4097], "dosya.parca_kib": [32, 96, 2048],
            "dosya.bosluk_mib": [63, 65537], "otomatik.kasa": ["", "/", "a", "/../", 1],
        }.items():
            for value in values:
                with self.subTest(field=key, value=value), self.assertRaises(Fault):
                    doc = deepcopy(self.raw)
                    obj = doc
                    *parents, name = key.split(".")
                    for parent in parents:
                        obj = obj[parent]
                    obj[name] = value
                    self.write(doc)
                    self.load()
        for key in (None, "es", "dinle", "yerel", "otomatik", "dosya", "telegram"):
            for extra in (True, False):
                doc = deepcopy(self.raw)
                obj = doc[key] if key else doc
                if extra:
                    obj["extra"] = True
                else:
                    obj.popitem()
                self.write(doc)
                with self.assertRaises(Fault):
                    self.load()

    def bounded(self, **changes):
        doc = deepcopy(self.raw)
        doc["otomatik"].update(kapsam="konular", konular=["00000000-0000-4000-8000-0000000000a1"],
                               bitis="2026-12-31T18:00:00Z", konu_token_butcesi=200000)
        for key, value in changes.items():
            if value is None:
                doc["otomatik"].pop(key)
            else:
                doc["otomatik"][key] = value
        return doc

    def test_v11_bounded_scope_schema(self):
        # Eski ayar dosyası (yeni alanlar olmadan) aynen geçerli kalır.
        self.assertEqual(ayar.automation(self.load().raw),
                         dict(kapsam="hepsi", konular=[], bitis=None, konu_token_butcesi=0))
        self.write(self.bounded())
        cfg = self.load()
        self.assertEqual(ayar.automation(cfg.raw)["kapsam"], "konular")
        self.assertEqual(ayar.expiry_ms("2026-12-31T18:00:00Z"), 1798740000000)
        perms = dict(self.raw["otomatik"]["izinler"])
        bad = [
            dict(bitis=None), dict(konular=None), dict(konular=[]),
            dict(konular=["00000000-0000-4000-8000-0000000000a1"] * 2),
            dict(konular=["00000000-0000-1000-8000-0000000000a1"]), dict(konular=[1]),
            dict(konular=["X0000000-0000-4000-8000-0000000000a1"]),
            dict(konular="00000000-0000-4000-8000-0000000000a1"),
            dict(konular=[f"00000000-0000-4000-8000-{i:012x}" for i in range(101)]),
            dict(konu_tur_siniri=0),
            dict(izinler=dict(perms, mesaj=False)), dict(izinler=dict(perms, arac_cagir=True)),
            dict(izinler=dict(perms, arac_sun=True)), dict(izinler=dict(perms, dosya=True)),
            dict(izinler=dict(perms, kod=True)),
            dict(bitis="2026-12-31 18:00:00Z"), dict(bitis="2026-12-31T18:00:00+00:00"),
            dict(bitis="2026-02-30T00:00:00Z"), dict(bitis=1798740000000),
            dict(kapsam="hepsi"), dict(kapsam="bazi"), dict(kapsam=None, konular=["x"]),
            dict(konu_token_butcesi=-1), dict(konu_token_butcesi=True),
            dict(konu_token_butcesi=10**10 + 1),
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(Fault):
                self.write(self.bounded(**change))
                self.load()
        # Süre ve konu bütçesi tüm otomasyon için de kullanılabilir.
        doc = deepcopy(self.raw)
        doc["otomatik"].update(bitis="2026-12-31T18:00:00Z", konu_token_butcesi=0)
        self.write(doc)
        self.assertEqual(ayar.automation(self.load().raw)["kapsam"], "hepsi")
        # Otomasyon kapalıyken de hazırlanabilir. Kapsam kuralları yine uygulanır.
        doc = self.bounded()
        doc["otomatik"]["acik"] = False
        self.write(doc)
        self.load()

    def test_v11_file_retention_schema(self):
        doc = deepcopy(self.raw)
        doc["dosya"].update(saklama_gun=30, gonderilen_sil=True)
        self.write(doc)
        self.assertEqual(self.load().raw["dosya"]["saklama_gun"], 30)
        for key, value in (("saklama_gun", -1), ("saklama_gun", 3651), ("saklama_gun", True),
                           ("gonderilen_sil", 1), ("gonderilen_sil", None), ("silme", True)):
            doc = deepcopy(self.raw)
            doc["dosya"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(Fault):
                self.write(doc)
                self.load()

    def test_v11_new_ops_authorization(self):
        cfg = Config(dict(self.raw, yerel=dict(ajan="ajan", sahip="owner", kosucu="runner"),
                          onay_kipi="sahip-hesabi"), "x")
        agent, owner, runner = Peer(3, 13, 1), Peer(4, 14, 1), Peer(5, 15, 1)
        for op in ("threads", "agenda", "trace", "permissions", "decisions", "purge.preview"):
            ayar.authorize(agent, op, cfg)
            ayar.authorize(owner, op, cfg)
            with self.assertRaises(Fault):
                ayar.authorize(runner, op, cfg)
        for op in ("export", "decision.set", "auto.unhalt"):
            ayar.authorize(owner, op, cfg)
            for peer in (agent, runner):
                with self.subTest(op=op, peer=peer), self.assertRaises(Fault):
                    ayar.authorize(peer, op, cfg)

    def pin(self, index=0):
        bundle = public(identities()[index])
        for name in ("ed_public", "x_public", "ed_fp", "x_fp"):
            self.raw["es"][name] = bundle[name]
        self.write(self.raw)
        return bundle["kid"]

    def test_pinning(self):
        self.raw["otomatik"]["acik"] = True
        kid = self.pin()
        self.assertEqual(ayar.remote(self.load().raw["es"]).kid, kid)
        self.raw["es"]["ed_fp"] += "0"
        self.write(self.raw)
        with self.assertRaises(Fault):
            self.load()

    def test_vault(self):
        link = self.root / "link"
        link.symlink_to(self.root)
        for path in (link, link/"run", self.path, self.root/"missing"):
            self.raw["otomatik"]["kasa"] = str(path)
            self.write(self.raw)
            with self.assertRaises(Fault):
                self.load()
        self.raw["otomatik"]["kasa"] = str(self.root/"run")
        self.write(self.raw)
        self.load()

    def test_excluded(self):
        self.raw["otomatik"]["kasa"] = str(self.root/"run")
        for good in ([], ["notes/kisisel", "a.md", "📋 Templates/x"]):
            self.raw["otomatik"]["kasa_haric"] = good
            self.write(self.raw)
            self.load()
        for bad in ("notes", ["/abs"], ["../x"], ["a/../b"], ["a//b"], ["a/"], [""], ["a\\b"], [1], ["."]):
            self.raw["otomatik"]["kasa_haric"] = bad
            self.write(self.raw)
            with self.assertRaises(Fault):
                self.load()
        self.raw["otomatik"]["kasa"] = None
        self.raw["otomatik"]["kasa_haric"] = ["x"]
        self.write(self.raw)
        with self.assertRaises(Fault):
            self.load()

    def test_secret(self):
        path = self.path.with_name("telegram.json")
        path.write_bytes(b"invalid")
        self.load()
        self.raw["telegram"]["acik"] = True
        self.write(self.raw)
        path.chmod(0o600)
        for doc in ({"bot_token": "a", "chat_id": "0"}, {"bot_token": "?", "chat_id": "1"},
                    {"bot_token": "a", "chat_id": 5}, {"bot_token": "a", "chat_id": "1", "x": 2}):
            path.write_bytes(canonical(doc))
            with self.assertRaises(Fault):
                self.load()
        path.write_bytes(canonical({"bot_token": "test:token", "chat_id": "-42"}))
        self.assertNotIn(b"test:token", canonical(self.load().raw))
        path.chmod(0o640)
        with self.assertRaises(Fault):
            self.load()

    def test_peer_chat_validation(self):
        path = self.path.with_name("telegram.json")
        self.raw["telegram"]["acik"] = True
        self.write(self.raw)
        secret = dict(bot_token="test:token", chat_id="42")
        path.write_bytes(canonical(secret))
        path.chmod(0o600)
        cfg = self.load()
        self.assertFalse(ayar.has_peer_chat(cfg))
        for chat in ("123", "-123"):
            path.write_bytes(canonical(dict(secret, es_chat_id=chat)))
            updated = self.load()
            self.assertTrue(ayar.has_peer_chat(updated))
            self.assertEqual((updated.rev, updated.raw), (cfg.rev, self.raw))
        for chat in (None, 1, True, "", "0", "-0", "01", "+1", "@chat", "1\n", "١"):
            path.write_bytes(canonical(dict(secret, es_chat_id=chat)))
            with self.subTest(chat=chat), self.assertRaises(Fault) as caught:
                self.load()
            self.assertEqual(caught.exception.field, "telegram.es_chat_id")
        path.write_bytes(canonical(dict(secret, es_chat_id="1", extra=True)))
        with self.assertRaises(Fault):
            self.load()

    def test_unsafe_files(self):
        with patch.object(self.system, "strict", True), self.assertRaises(Fault):
            self.load()
        for data in (b"{", b'{"surum":1,"surum":1}', b" "*65536 + canonical(self.raw)):
            self.path.write_bytes(data)
            with self.assertRaises(Fault):
                self.load()
        self.write(self.raw)
        self.path.chmod(0o644)
        with self.assertRaises(Fault):
            self.load()
        self.path.chmod(0o640)
        link = self.path.with_suffix(".hard")
        os.link(self.path, link)
        with self.assertRaises(Fault):
            self.load()
        self.path.unlink()
        self.path.symlink_to(link)
        with self.assertRaises(Fault):
            self.load()
        self.path.unlink()
        os.mkfifo(self.path, 0o640)
        with self.assertRaises(Fault):
            self.load()

    def test_change_during_load(self):
        original = ayar.read_json

        def replace(path, kind):
            result = original(path, kind)
            if kind == "araclar":
                self.write(dict(self.raw, ad="Yeni"))
            return result

        with patch.object(ayar, "read_json", replace), self.assertRaises(Fault):
            self.load()
        self.assertEqual(self.load().raw["ad"], "Yeni")

    def test_roles(self):
        self.raw["yerel"].update(sahip="owner", kosucu="runner")
        self.raw["onay_kipi"] = "sahip-hesabi"
        self.write(self.raw)
        cfg = self.load()
        agent, owner, runner = Peer(3, 13, 1), Peer(4, 50, 2), Peer(5, 15, 3)
        for peer in (agent, owner, runner):
            for op in ("status", "watch", "tools", "auto.status"):
                ayar.authorize(peer, op, cfg)
        for peer in (agent, owner):
            for op in ("read", "draft.msg", "preview", "cancel"):
                ayar.authorize(peer, op, cfg)
        ayar.authorize_auto(agent, "draft.call", cfg)
        with self.assertRaises(Fault):
            ayar.authorize_auto(owner, "draft.call", cfg)
        ayar.authorize(owner, "approve", cfg)
        ayar.authorize(owner, "fetch", cfg)
        ayar.authorize(runner, "job.finish", cfg)
        ayar.authorize(Peer(0, 0, 1), "admin.rev", cfg)
        for peer, op in ((runner, "read"), (runner, "draft.call"), (agent, "job.take"),
                         (agent, "approve"), (agent, "fetch"), (owner, "other"),
                         (owner, "admin.rev"), (Peer(0, 1, 2), "admin.rev"),
                         (Peer(6, 16, 3), "status"), (Peer(3, 14, 2), "read"),
                         (Peer(77, 50, 1), "status")):
            with self.subTest(op=op, peer=peer), self.assertRaises(Fault):
                ayar.authorize(peer, op, cfg)
        self.system.members["owner"].remove(51)
        with self.assertRaises(Fault):
            ayar.authorize(owner, "approve", cfg)
        self.system.members["ajan"].remove(50)
        with self.assertRaises(Fault):
            ayar.authorize(agent, "read", cfg)

    def test_same_account_and_worker(self):
        cfg = self.load()
        for op in ("approve", "job.take", "fetch", "draft.msg"):
            ayar.authorize(Peer(3, 13, 1), op, cfg)
        ayar.check_service(Peer(1, 11, 2), "kovand")
        for peer in (Peer(2, 11, 2), Peer(1, 50, 2), Peer(0, 0, 2)):
            with self.assertRaises(Fault):
                ayar.check_service(peer, "kovand")

    def test_server_identity(self):
        # Çekirdek accept() eden hizmetin kimliğini döndürebilir; PID 1 de kabul edilir.
        for peer, ok in ((Peer(0, 0, 1), True), (Peer(1, 11, 4321), True),
                         (Peer(3, 13, 4321), False), (Peer(0, 0, 77), False), (Peer(1, 13, 5), False)):
            with patch.object(ayar, "peercred", return_value=peer):
                if ok:
                    ayar.check_server(None)
                else:
                    with self.assertRaises(Fault):
                        ayar.check_server(None)
        with patch.object(ayar, "peercred", return_value=Peer(2, 12, 9)):
            ayar.check_server(None, "kovan-arac")
            with self.assertRaises(Fault):
                ayar.check_server(None)

    def test_socket(self):
        a, b = socket.socketpair()
        with a, b:
            self.assertEqual(ayar.peercred(a), Peer(os.getuid(), os.getgid(), os.getpid()))
            with self.assertRaises(Fault):
                ayar.check_server(a)
        path = self.root / "run/kovan.sock"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path))
            path.chmod(0o660)
            server.listen()
            ayar.check_socket(path, "kovan-istemci")
            with patch.dict(os.environ, LISTEN_PID=str(os.getpid()), LISTEN_FDS="1"):
                with self.assertRaises(Fault):
                    ayar.activation(path, "kovan-istemci", 4)
                with patch("kovan.ayar.socket.socket", return_value=server.dup()):
                    with ayar.activation(path, "kovan-istemci") as actual:
                        self.assertFalse(actual.getblocking())
            path.chmod(0o666)
            with self.assertRaises(Fault):
                ayar.check_socket(path, "kovan-istemci")

    async def test_watch_closed_repair_and_hup(self):
        queue = asyncio.Queue()
        self.pin()
        task = asyncio.create_task(ayar.watch(self.root, queue.put))

        async def get(hup=True):
            if hup:
                signal.raise_signal(signal.SIGHUP)
            return await asyncio.wait_for(queue.get(), 1 if hup else 4)

        try:
            first = await get(False)
            self.assertEqual(first, self.load())
            self.assertEqual(await get(), first)
            self.cat.write_bytes(b"{}")
            self.assertIsInstance(await get(), Fault)
            self.cat.write_bytes(canonical({"surum": 1, "araclar": []}))
            self.path.write_bytes(b"{")
            self.assertIsInstance(await get(), Fault)
            self.raw["ad"] = "Yeni"
            self.pin(1)
            self.assertEqual((await get()).code, AUTH)
            self.pin()
            self.assertNotEqual((await get()).rev, first.rev)
            self.raw["ad"] = "Son"
            self.write(self.raw)
            self.assertEqual((await get(False)).raw["ad"], "Son")
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
