"""Kovand yaşam döngüsü. Tek DB, tek etkin eş ve seri araç işçisi."""

import argparse
import asyncio
import os
import signal
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import araclar, ayar, dosya, ipc, isci, politika, tasima, telegram, uygulama
from .cli import read_identity
from .depo import Store
from .protokol import decode
from .sozlesme import Clock, Config, Context, Fault, Peer
from .teslim import Delivery
from kovan.sozlesme import SERVICE_USER


@dataclass
class _Daemon(Context):
    connected: bool = False
    fault: Fault | None = None
    catalog: araclar.Catalog | None = None


def _attach(ctx, cfg):
    peer = ayar.remote(cfg.raw["es"])
    stream = ctx.store.query("stream", {})
    if not peer and not stream:
        return
    if not peer or stream.get("mode") != ctx.mode:
        raise Fault("auth", "es")

    def incoming(tx, body, effect):
        with politika.bind(ctx):
            uygulama.apply_incoming(tx, body, effect)

    ctx.delivery = Delivery(ctx.store, ctx.me, peer, incoming, cfg)
    ctx.peer = peer


def build(mode: str, root: Path, clock: Clock) -> Context:
    if mode not in ("server", "client"):
        raise Fault("schema", "mode")
    me = read_identity(root)
    # İlk DB yalnız çevrimdışı anahtar üretiminde yaratılır.
    store = Store.open(root, clock)
    ctx = _Daemon(mode, root, clock, Config({}, ""), me, None, store, None,
                  asyncio.Event(), asyncio.Event())
    try:
        ctx.cfg = ayar.service_config(root)
        _attach(ctx, ctx.cfg)
    except Fault as exc:
        ctx.fault = Fault(exc.code, exc.field)
        if not ctx.cfg.raw:
            # Yalnız rol alanları doğrulanabiliyorsa yerel tanıya izin ver.
            try:
                raw = ayar.read_json(root / "etc/kovan/ayarlar.json", "ayarlar")
                ayar._roles(raw)
                ctx.cfg = Config(raw, "")
            except (Fault, KeyError, TypeError):
                pass
    return ctx


def _invalidate(tx, ctx, fault):
    tx.execute("""UPDATE auto_jobs SET state='skipped',reason='policy'
               WHERE state='pending'""", ())
    # Kirayı koru. Eski eylem artık geçersiz, kullanım bildirimi hâlâ bekleniyor.
    tx.execute("UPDATE auto_jobs SET reason='policy' WHERE state='running'", ())
    if ctx.delivery:
        uygulama.event(tx, ctx, "fault" if fault else "policy")
    if fault:
        _demote(tx, ctx)


def _demote(tx, ctx):
    # Bozuk ilk ayarda Delivery henüz kurulmamış olabilir.
    rows = tx.all("""SELECT c.s,c.id FROM calls c JOIN streams t USING(s)
                   WHERE t.state='active' AND c.state='ready' AND c.decision_uid IS NULL""", ())
    for row in rows:
        uygulama.call_state(tx, row["s"], row["id"], "pending_owner")
        if ctx.delivery:
            uygulama.event(tx, ctx, "approval", row["id"], not ctx.fault)


def _publish(tx, ctx, changed, recovering, *, startup):
    cfg, cat, s = ctx.cfg, ctx.catalog, ctx.delivery.s
    now = ctx.clock.wall_ms()
    if recovering:
        # Ayar hatasında işçi iptal edilir, dış koşucunun kirası ise sürer.
        politika.expire_jobs(tx, now, restart=startup, cfg=cfg)
    if changed:
        _invalidate(tx, ctx, False)
    tx.execute("INSERT OR REPLACE INTO meta VALUES('policy_rev',?)", (cfg.rev,))
    for row in tx.all("""SELECT id,state FROM calls WHERE s=? AND
            ((? AND state='running') OR (state IN ('pending_owner','ready') AND rev<>?))""",
            (s, recovering, cat.rev)):
        status = "interrupted" if row["state"] == "running" else "invalid"
        uygulama.result(tx, ctx, row["id"], status)
    auto = cfg.raw["otomatik"]
    if not auto["acik"] or not auto["izinler"]["arac_sun"]:
        _demote(tx, ctx)
    try:
        politika.budget(tx, cfg, now)
    except Fault as exc:
        if exc.field != "clock":
            raise
    if not tx.one("SELECT 1 FROM catalogs WHERE s=? AND dir='out' AND rev=?", (s, cat.rev)):
        data = dict(rev=cat.rev, tools=cat.public)
        ctx.delivery.enqueue(tx, "tool.list", str(uuid4()), data)
        uygulama.catalog(tx, ctx, "out", data)


def _take_call(tx, ctx):
    now, s = ctx.clock.wall_ms(), ctx.delivery.s
    politika.expire_jobs(tx, now, cfg=ctx.cfg)
    call = tx.one("""SELECT id AS call_id,rev,name,args FROM calls
                  WHERE s=? AND state='ready' ORDER BY rowid LIMIT 1""", (s,))
    if call:
        call["args"] = decode(call["args"], 16384)
        araclar.plan(ctx.catalog, call)
        if not tx.execute("""UPDATE calls SET state='running',started=?
                          WHERE s=? AND id=? AND state='ready'""", (now, s, call["call_id"])):
            raise Fault("conflict")
        tx.execute("UPDATE items SET state='running' WHERE s=? AND id=?", (s, call["call_id"]))
    return call


async def _worker(ctx):
    while not ctx.stop.is_set() and not ctx.fault:
        call = ctx.store.write(lambda tx: _take_call(tx, ctx))
        if not call:
            await asyncio.sleep(0.25)
            continue
        # running kalıcı. RPC koparsa aynı çağrı bir daha çalıştırılmaz.
        try:
            outcome = await isci.request(call)
        except (Fault, OSError):
            outcome = "interrupted"
        ctx.store.write(lambda tx: uygulama.result(tx, ctx, call["call_id"], outcome))
        ctx.wake.set()


HOUSEKEEPING_S = 30
RETENTION_S = 3600


async def _housekeeping(ctx):
    """Süre dolumunda kapanış bildirimi. Saklama temizliği yalnız dosya.saklama_gun > 0 iken."""
    last = None
    while not ctx.stop.is_set() and not ctx.fault:
        rows = []
        try:
            with politika.bind(ctx):
                ctx.store.write(lambda tx: politika.housekeeping(tx, ctx.cfg, ctx.clock.wall_ms()))
                if last is None or ctx.clock.monotonic() - last >= RETENTION_S:
                    rows = ctx.store.write(lambda tx: uygulama.retention(tx, ctx))
                    last = ctx.clock.monotonic()
            for row in rows:
                await asyncio.to_thread(dosya.purge_copy, ctx.root, row)
        except Fault:
            # Geçici depo hatası hizmeti durdurmaz. Silinemeyen kopyayı recover() tamamlar.
            pass
        try:
            await asyncio.wait_for(ctx.stop.wait(), HOUSEKEEPING_S)
        except asyncio.TimeoutError:
            pass


class _Services:
    def __init__(self, ctx):
        self.ctx = ctx
        self.tasks = {}
        self.first = True
        self.failure = None

    def on_hup(self):
        politika.check_clock(self.ctx.clock, reset=True)

    def start(self, key, function, *args):
        async def supervise():
            try:
                await function(self.ctx, *args)
                if not self.ctx.stop.is_set():
                    raise Fault("closed")
            except Exception as exc:
                self.failure = exc
                self.ctx.stop.set()

        self.tasks[key] = asyncio.create_task(supervise(), name="kovan-" + key)

    async def cancel(self, *keys):
        tasks = [self.tasks.pop(key) for key in keys if key in self.tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def __call__(self, state):
        await self.apply(state)
        if self.first:
            # İlk doğrulama ve dosya uzlaştırması bitene kadar IPC açılmaz.
            self.first = False
            activated = self.ctx.root == Path("/") or "LISTEN_FDS" in os.environ
            self.start("ipc", ipc.listen, 3 if activated else -1)
        return self.ctx.fault is None

    async def apply(self, state):
        ctx, first = self.ctx, self.first
        old = ctx.cfg
        try:
            if isinstance(state, Fault):
                raise state
            if ctx.delivery and ayar.remote(state.raw["es"]) != ctx.peer:
                raise Fault("auth", "es")
            if not ctx.delivery:
                _attach(ctx, state)
            cat = araclar.read_catalog(ctx.root / "etc/kovan/araclar.json",
                                       state.raw["otomatik"]["kasa"])
        except Fault as exc:
            close = first or not ctx.fault
            ctx.fault = Fault(exc.code, exc.field)
            if close:
                ctx.store.write(lambda tx: _invalidate(tx, ctx, True))
                await self.cancel("transport", "worker", "telegram", "housekeeping")
            return

        reconnect = (not old.rev or old.raw["dinle"] != state.raw["dinle"]
                     or old.raw["es"]["url"] != state.raw["es"]["url"])
        changed = old.rev != state.rev or (ctx.catalog is not None and ctx.catalog.rev != cat.rev)
        startup = ctx.catalog is None
        recovering = startup or ctx.fault is not None
        if ctx.delivery and recovering:
            recovery = asyncio.create_task(asyncio.to_thread(ctx.delivery.recover))
            try:
                await asyncio.shield(recovery)
            except asyncio.CancelledError:
                await recovery
                raise

        def publish(tx):
            ctx.cfg, ctx.catalog, ctx.fault = state, cat, None
            if ctx.delivery:
                ctx.delivery.cfg = state
                _publish(tx, ctx, changed, recovering, startup=startup)

        ctx.store.write(publish)
        if reconnect:
            await self.cancel("transport")
        if not ctx.delivery or ctx.stop.is_set():
            return
        ctx.wake.set()
        if "transport" not in self.tasks:
            self.start("transport", tasima.serve if ctx.mode == "server" else tasima.connect)
        if "worker" not in self.tasks:
            self.start("worker", _worker)
        if "telegram" not in self.tasks:
            self.start("telegram", telegram.deliver)
        if "housekeeping" not in self.tasks:
            self.start("housekeeping", _housekeeping)


async def run(ctx: Context) -> None:
    services = _Services(ctx)

    with politika.bind(ctx):
        try:
            services.on_hup()
            watcher = asyncio.create_task(ayar.watch(ctx.root, services))
            stopping = asyncio.create_task(ctx.stop.wait())
            try:
                done, _ = await asyncio.wait((watcher, stopping), return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    watcher.result()
                if services.failure:
                    raise services.failure
            finally:
                watcher.cancel()
                stopping.cancel()
                await asyncio.gather(watcher, stopping, return_exceptions=True)
        finally:
            ctx.stop.set()
            await services.cancel(*services.tasks)
            ctx.store.close()


async def _main(mode):
    ayar.check_service(Peer(os.geteuid(), os.getegid(), os.getpid()), SERVICE_USER)
    ctx = build(mode, Path("/"), Clock())
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, ctx.stop.set)
    try:
        await run(ctx)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main() -> int:
    parser = argparse.ArgumentParser(prog="kovand")
    parser.add_argument("--mode", choices=("server", "client"), required=True)
    try:
        asyncio.run(_main(parser.parse_args().mode))
    except KeyboardInterrupt:
        return 130
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
