"""Canlı duman testi: geçici iki uç, istemci gerçek wss://ALAN/ws adresine bağlanır.

Ağsız test takımına girmez (dosya adı test_ ile başlamaz). Sunucu tarafı yerel
127.0.0.1:PORT'u dinler; nginx ve Cloudflare bu porta yönlendirmelidir. Üretim
kovand'ı bu sırada DURMUŞ olmalıdır (aynı port).

Kullanım: KOVAN_CANLI_URL=wss://kovan.example.com/ws KOVAN_CANLI_PORT=8765 \
          python -m unittest tests.canli -v
"""

import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from kovan import ayar, cli, daemon, kripto, tasima
from kovan.sozlesme import Clock, Peer
from tests.destek import temp_root
from tests.test_ayar import Accounts, EXAMPLE
from tests import test_entegrasyon as _te
from tests.test_entegrasyon import one, until, write

URL = os.environ.get("KOVAN_CANLI_URL", "")
PORT = int(os.environ.get("KOVAN_CANLI_PORT", "8765"))


@unittest.skipUnless(URL.startswith("wss://"), "KOVAN_CANLI_URL verilmedi")
class Canli(_te.Pair):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        self.enter = enter
        a, b = enter(temp_root()), enter(temp_root())
        enter(patch.object(ayar, "SYSTEM", Accounts()))
        enter(patch.object(ayar, "check_server", lambda sock, name=None: None))
        enter(patch.object(ayar, "peercred", return_value=Peer(3, 13, 1)))
        enter(patch.object(tasima, "_BACKOFF", (0.5,)))
        self.sessions = []
        keys = [cli._offline(root, "generate", {"yenile": False}) for root in (a, b)]
        stream = kripto.stream_id(*(key["kid"] for key in keys))
        for root, key, mode in ((a, keys[1], "server"), (b, keys[0], "client")):
            cli._offline(root, "activate", dict(s=stream, kid=key["kid"], mode=mode))
            cfg = json.loads(EXAMPLE.read_text())
            cfg["es"].update({k: key[k] for k in ("ed_public", "x_public", "ed_fp", "x_fp")})
            cfg["dinle"]["port"] = PORT
            cfg["es"]["url"] = URL
            cfg["otomatik"].update(kasa=None, acik=False)
            write(root / "etc/kovan/ayarlar.json", cfg)
            write(root / "etc/kovan/araclar.json", dict(surum=1, araclar=[]))
        self.a = daemon.build("server", a, Clock())
        self.b = daemon.build("client", b, Clock())
        self.tasks = {}
        self.addAsyncCleanup(self.shutdown)
        self.start(self.a)
        self.start(self.b)
        await until(lambda: self.a.connected and self.b.connected)

    async def test_cloudflare_round_trip(self):
        mid = await self.message(self.a, "Cloudflare üzerinden merhaba")
        item, = (await self.rpc(self.b, "read"))["items"]
        self.assertEqual((item["id"], item["content"]["text"]), (mid, "Cloudflare üzerinden merhaba"))
        reply = await self.message(self.b, "Aldım", item["n"])
        back, = (await self.rpc(self.a, "read"))["items"]
        self.assertEqual(back["id"], reply)

    # Ağsız takımdaki diğer senaryolar burada koşmaz.
    test_messages_mark_reply_and_ack_loss = None


for _name in [n for n in dir(_te.Pair) if n.startswith("test_")]:
    if _name != "test_cloudflare_round_trip" and not hasattr(Canli.__dict__, _name):
        setattr(Canli, _name, None)


if __name__ == "__main__":
    unittest.main()
