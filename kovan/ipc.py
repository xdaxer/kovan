"""Yerel Kovan RPC. Her bağlantı bir istek veya tek bir akış taşır."""

import asyncio
import hashlib
import os
import re
import socket
import stat
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import AsyncIterator

from . import ayar
from .cerceve import read_frame, write_frame
from .protokol import MAX_INT, b64, canonical, unb64, validate_data
from .sozlesme import Context, Event, Fault, Obj, Peer

SOCKET = Path("/run/kovan.sock")
BLOCK = 256 * 1024
_WATCH_LIMIT = 4
_watchers = {}
FIELDS = {
    "status": "", "read": "hepsi konu sonra adet isaretleme", "mark": "items",
    "draft.msg": "baslik metin konu yanit otomatik", "draft.call": "name parametre konu otomatik",
    "draft.file": "name size kod konu otomatik", "preview": "id", "approve": "id ozet",
    "cancel": "id", "tools": "karsi", "files": "sonra adet", "fetch": "id",
    "config": "", "validate": "", "public": "", "watch": "sonra bir bekle tur yon",
    "purge": "id once gonderilen", "auto.resume": "id",
    "telegram.reply": "kimden n metin",
    "auto.status": "", "admin.rev": "", "job.take": "",
    "job.finish": "trigger_id lease policy_rev action usage",
    "job.fail": "trigger_id lease code usage",
    # v1.1 yerel görünümler. Tel protokolüne dokunmaz.
    "threads": "sonra adet", "agenda": "kisa", "export": "konu sonra", "trace": "id kod",
    "permissions": "", "decisions": "durum sonra adet", "decision.set": "id durum",
    "auto.unhalt": "", "purge.preview": "id once gonderilen",
}
OPTIONAL = {"hepsi", "konu", "sonra", "adet", "isaretleme", "yanit", "otomatik",
            "karsi", "bir", "bekle", "tur", "yon", "usage", "kisa", "durum"}
# Tam olarak biri verilmesi gereken seçenekler.
EXACT = {"purge": ({"id"}, {"once"}, {"gonderilen"}),
         "purge.preview": ({"id"}, {"once"}, {"gonderilen"}),
         "trace": ({"id"}, {"kod"})}
REQUIRED = {"export": {"konu"}, "decision.set": {"id", "durum"}}
EVENT_KINDS = ("message", "call", "result", "file", "approval", "delivery", "policy", "limit",
               "job", "fault")
DECISIONS = ("open", "accepted", "rejected", "deferred")


def _require(ok, field=None):
    if not ok:
        raise Fault("schema", field)


def _uuid(value):
    try:
        parsed = uuid.UUID(value)
        return parsed.version == 4 and str(parsed) == value
    except (AttributeError, TypeError, ValueError):
        return False


def _int(n, low=0, high=MAX_INT):
    return type(n) is int and low <= n <= high


def validate(op, args):
    _require(type(op) is str and op in FIELDS and type(args) is dict)
    keys = set(FIELDS[op].split())
    required = keys if op == "draft.file" else (keys - OPTIONAL) | REQUIRED.get(op, set())
    if op in EXACT:
        _require(args.keys() in EXACT[op])
        if "once" in args:
            _require(_int(args["once"], 1, MAX_INT // 86400000), "once")
    else:
        _require(required <= args.keys() <= keys)
    for key, value in args.items():
        if key == "kod" and op == "trace":
            _require(type(value) is str and re.fullmatch("[0-9a-f]{6}", value), key)
        elif key == "konu" and op == "export":
            _require(_uuid(value) or _int(value, 1), key)
        elif key in ("konu", "yanit", "id"):
            _require(_uuid(value) or _int(value, 1) or (key != "id" and value is None), key)
        elif key == "gonderilen":
            _require(value is True, key)
        elif key == "tur":
            _require(type(value) is list and 1 <= len(value) <= len(EVENT_KINDS)
                     and len(set(value)) == len(value)
                     and all(kind in EVENT_KINDS for kind in value), key)
        elif key == "yon":
            _require(value in ("in", "out"), key)
        elif key == "durum":
            _require(value in DECISIONS, key)
        elif key == "usage":
            from .politika import tokens
            _require(value is None or tokens(value) is not None, key)
        elif key in ("hepsi", "isaretleme", "otomatik", "kod", "karsi", "bir", "kisa"):
            _require(type(value) is bool, key)
        elif key in ("size", "sonra"):
            _require(_int(value), key)
        elif key in ("adet", "bekle"):
            _require(_int(value, 1, 100 if key == "adet" else 86400), key)
        elif key in ("ozet", "policy_rev"):
            _require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), key)
        elif key == "trigger_id":
            _require(_uuid(value), key)
        elif key == "lease":
            unb64(value, 32)
        elif key == "action":
            from .oto import validate_action
            validate_action(value)
        elif key == "code":
            from .oto import FAIL_CODES
            _require(value in FAIL_CODES)
        elif key == "items":
            _require(type(value) is list and 1 <= len(value) <= 100)
            for item in value:
                _require(type(item) is dict and item.keys() == {"n", "version"}
                         and _int(item["n"], 1) and _int(item["version"], 1))
    if op == "telegram.reply":
        _require(args["kimden"] in ("sahip", "es"), "kimden")
        _require(_int(args["n"], 1), "n")
        validate_data("relay.msg", dict(reply_to=str(uuid.uuid4()), text=args["metin"]))
    elif op == "draft.msg":
        validate_data("msg", dict(subject=args["baslik"], text=args["metin"],
                                  thread=str(uuid.uuid4()), reply_to=None))
    elif op == "draft.call":
        validate_data("tool.call", dict(name=args["name"], args=args["parametre"],
                                        rev="0"*64, thread=None))
    elif op == "draft.file":
        validate_data("file.offer", dict(name=args["name"], size=args["size"], kind="code",
                      mime="application/octet-stream", chunk=65536, sha256="0"*64, thread=None))


async def _wait(coro, seconds=30):
    try:
        return await asyncio.wait_for(coro, seconds)
    except asyncio.TimeoutError:
        raise Fault("timeout", retryable=True) from None


async def _send(writer, value):
    await _wait(write_frame(writer, value))


async def _response(reader, rid, timeout=5):
    value = await _wait(read_frame(reader), timeout)
    _require(value.keys() == {"v", "rid", "ok", "data", "error"}
             and value["rid"] == rid and _int(value["v"], 1, 1))
    error = value["error"]
    if value["ok"] is False:
        _require(value["data"] is None and type(error) is dict
                 and error.keys() == {"code", "field"} and type(error["code"]) is str
                 and (error["field"] is None or type(error["field"]) is str))
        raise Fault(error["code"], error["field"])
    _require(value["ok"] is True and error is None and type(value["data"]) is dict)
    return value["data"]


@asynccontextmanager
async def _request(op, args):
    validate(op, args)
    try:
        SOCKET.lstat()
        ayar.check_socket(SOCKET, "kovan-istemci")
        reader, writer = await _wait(asyncio.open_unix_connection(SOCKET), 5)
    except PermissionError:
        raise Fault("policy") from None
    except OSError:
        raise Fault("closed", retryable=True) from None
    try:
        try:
            ayar.check_server(writer.get_extra_info("socket"))
        except Fault:
            raise Fault("auth", "server") from None
        rid = str(uuid.uuid4())
        await _send(writer, dict(v=1, rid=rid, op=op, args=args))
        yield reader, writer, rid
    finally:
        writer.close()


async def call(op: str, args: Obj) -> Obj:
    if op in ("draft.file", "fetch", "watch"):
        raise Fault("schema")
    async with _request(op, args) as (reader, _, rid):
        return await _response(reader, rid)


_EVENT = {"cursor", "kind", "item_id", "created"}


@asynccontextmanager
async def watch(after, kinds=None, direction=None):
    args = {} if after is None else {"sonra": after}
    if kinds:
        args["tur"] = list(kinds)
    if direction is not None:
        args["yon"] = direction
    async with _request("watch", args) as (reader, _, rid):
        # İlk boş yanıt, kuyruk taramasından önce cursor'un sabitlendiğini bildirir.
        first = await _response(reader, rid)
        async def events():
            data = first
            while True:
                if not data:
                    data = await _response(reader, rid, None)
                _require(data.keys() in (_EVENT, _EVENT | {"n", "dir"})
                         and _int(data["cursor"], 1) and _int(data["created"])
                         and (data["item_id"] is None or _uuid(data["item_id"]))
                         and data["kind"] in EVENT_KINDS)
                if "n" in data:
                    _require(data["item_id"] is not None and _int(data["n"], 1)
                             and data["dir"] in ("in", "out"))
                yield Event(**data)
                data = None
        yield events()


async def subscribe(after: int) -> AsyncIterator[Event]:
    async with watch(after) as events:
        async for event in events:
            yield event


async def _blocks(reader, rid, size, expected=None):
    digest = hashlib.sha256()
    count = 0
    while True:
        frame = await _wait(read_frame(reader))
        _require(frame.get("rid") == rid)
        if frame.keys() == {"rid", "size", "sha256"}:
            if (not _int(frame["size"]) or frame["size"] != count or count != size
                    or frame["sha256"] != digest.hexdigest()
                    or expected is not None and expected != digest.hexdigest()):
                raise Fault("hash_mismatch")
            return
        _require(frame.keys() == {"rid", "offset", "bytes"}
                 and _int(frame["offset"]) and frame["offset"] == count
                 and type(frame["bytes"]) is str and len(frame["bytes"]) <= (4*BLOCK+2)//3)
        data = unb64(frame["bytes"])
        count += len(data)
        _require(0 < len(data) <= BLOCK and count <= size)
        digest.update(data)
        yield data


async def _stream(writer, rid, source, size):
    count = 0
    digest = hashlib.sha256()
    while True:
        block = await asyncio.to_thread(source.read, BLOCK)
        if not block:
            break
        if count + len(block) > size:
            raise Fault("conflict")
        digest.update(block)
        await _send(writer, dict(rid=rid, offset=count, bytes=b64(block)))
        count += len(block)
    if size != count:
        raise Fault("conflict")
    await _send(writer, dict(rid=rid, size=count, sha256=digest.hexdigest()))


async def upload(args, source):
    async with _request("draft.file", args) as (reader, writer, rid):
        await _response(reader, rid)
        await _stream(writer, rid, source, args["size"])
        return await _response(reader, rid, 30)


async def fetch(args, target):
    async with _request("fetch", args) as (reader, _, rid):
        meta = await _response(reader, rid)
        _require(_int(meta.get("size")) and type(meta.get("sha256")) is str)
        async for block in _blocks(reader, rid, meta["size"], meta["sha256"]):
            if target.write(block) != len(block):
                raise Fault("storage")
        return meta


def _reply(rid, data=None, error=None):
    return dict(v=1, rid=rid, ok=error is None, data=data, error=error)


async def _events(ctx, peer, args, rid, reader, writer):
    uid = peer.uid
    count = _watchers.get(uid, 0)
    if count >= _WATCH_LIMIT:
        raise Fault("busy", retryable=True)
    _watchers[uid] = count + 1
    disconnected = asyncio.create_task(reader.read(1))
    stream = asyncio.create_task(_send_events(ctx, peer, args, rid, writer))
    try:
        done, _ = await asyncio.wait((disconnected, stream), return_when=asyncio.FIRST_COMPLETED)
        if stream in done:
            await stream
    finally:
        _watchers[uid] -= 1
        if not _watchers[uid]:
            del _watchers[uid]
        disconnected.cancel()
        stream.cancel()
        await asyncio.gather(disconnected, stream, return_exceptions=True)


def is_owner(peer, cfg):
    try:
        ayar.authorize(peer, "approve", cfg)
        return True
    except Fault:
        return False


def _visible(row, owner, kinds, direction):
    # Yalnız sahibin okuyabildiği aktarım öğeleri diğer rollere hiç gösterilmez.
    if row["item_type"] == "relay.msg" and not owner:
        return False
    if kinds and row["kind"] not in kinds:
        return False
    return direction is None or row["item_dir"] == direction


def _event_view(row):
    view = {k: row[k] for k in ("cursor", "kind", "item_id", "created")}
    if row["item_n"] is not None:
        view.update(n=row["item_n"], dir=row["item_dir"])
    return view


async def _send_events(ctx, peer, args, rid, writer):
    from .ayar import authorize
    after = args.get("sonra")
    kinds, direction = set(args.get("tur") or ()), args.get("yon")
    if after is None:
        after = ctx.store.write(lambda tx: tx.one(
            "SELECT coalesce(max(n),0) AS n FROM events", ())["n"])
    await _send(writer, _reply(rid, {}))
    while not ctx.stop.is_set():
        if getattr(ctx, "fault", None):
            raise Fault("config")
        authorize(peer, "watch", ctx.cfg)
        owner = is_owner(peer, ctx.cfg)
        rows = ctx.store.query("events", {"after": after})["items"]
        for row in rows:
            after = row["cursor"]
            if not _visible(row, owner, kinds, direction):
                continue
            await _send(writer, _reply(rid, _event_view(row)))
            if args.get("bir"):
                return
        if not rows:
            await asyncio.sleep(0.25)


async def _check_file(ctx, id):
    # Büyük hash işlemi, onay Tx'inden önce ve olay döngüsü dışında.
    from .dosya import verify_stage
    row = ctx.store.write(lambda tx: tx.one("""
        SELECT f.id,f.size,f.sha256 FROM files f JOIN items i USING(s,id)
        JOIN streams t USING(s) WHERE t.state='active' AND i.state='draft'
        AND i.dir='out' AND (i.n=? OR i.id=?)""", (id, id)))
    if row:
        await asyncio.to_thread(verify_stage, ctx.root, row["id"], row)


async def _handle(ctx, peer, op, args, reader, writer, rid):
    from .ayar import authorize
    from .uygulama import dispatch
    if getattr(ctx, "fault", None) and op not in ("status", "config", "validate"):
        raise Fault("config", ctx.fault.field)
    authorize(peer, op, ctx.cfg)
    if args.get("otomatik"):
        ayar.authorize_auto(peer, op, ctx.cfg)
        auto = ctx.cfg.raw["otomatik"]
        permission = {"draft.msg": "mesaj", "draft.call": "arac_cagir", "draft.file": "dosya"}[op]
        if (not auto["acik"] or not auto["izinler"][permission]
                or args.get("kod") and not auto["izinler"]["kod"]):
            raise Fault("policy")
    if op == "watch":
        return await _wait(_events(ctx, peer, args, rid, reader, writer), args.get("bekle"))
    if op in ("preview", "cancel"):
        incoming = ctx.store.write(lambda tx: tx.one("""SELECT 1 FROM items i
            JOIN streams t USING(s) WHERE t.state='active' AND i.dir='in'
            AND i.type='tool.call' AND (i.n=? OR i.id=?)""", (args["id"], args["id"])))
        if incoming:
            authorize(peer, "approve", ctx.cfg)
    if op in ("preview", "approve"):
        await _check_file(ctx, args["id"])
        authorize(peer, op, ctx.cfg)
    if op == "draft.file":
        from . import dosya
        if args["size"] > ctx.cfg.raw["dosya"]["azami_mib"] << 20:
            raise Fault("too_large")
        cfg = ctx.cfg
        meta = dict(args, thread=args["konu"])
        if type(meta["thread"]) is int:
            row = ctx.store.write(lambda tx: tx.one("""SELECT id FROM items JOIN streams USING(s)
                WHERE streams.state='active' AND items.n=? AND items.type='msg'""", (args["konu"],)))
            if not row:
                raise Fault("unknown_ref")
            meta["thread"] = row["id"]
        await _send(writer, _reply(rid, {}))
        with dosya.bind(ctx.store, cfg):
            staged = await dosya.stage(_blocks(reader, rid, args["size"]), meta)
        try:
            if cfg.rev != ctx.cfg.rev:
                raise Fault("conflict")
            authorize(peer, op, ctx.cfg)
            if args["otomatik"]:
                ayar.authorize_auto(peer, op, ctx.cfg)
                if staged["data"]["kind"] == "code" and not cfg.raw["otomatik"]["izinler"]["kod"]:
                    raise Fault("policy")
            data = await dispatch(ctx, peer, op, dict(args, staged=staged))
        except BaseException:
            # Belirsiz COMMIT bağlantıyı kapatır. DB yokluğu kanıtlamadan silme.
            fid = staged["id"]
            try:
                saved = ctx.store.write(lambda tx: tx.one("SELECT 1 FROM files WHERE id=?", (fid,)))
            except Fault:
                # Kapalı veya erişilemeyen DB için kopyayı kurtarmaya bırak.
                saved = True
            if not saved:
                await asyncio.to_thread(dosya.purge_copy, ctx.root, dict(id=fid, dir="out"))
            raise
    else:
        data = await dispatch(ctx, peer, op, args)
    if op == "fetch":
        _require(_uuid(data["id"]) and _int(data["size"]))
        from .depo import directory
        with directory(ctx.root, "gelen") as parent:
            fd = os.open(data["id"] + ".bin", os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK,
                         dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_size != data["size"]
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.geteuid()):
                raise Fault("storage")
            await _send(writer, _reply(rid, data))
            await _stream(writer, rid, source, data["size"])
        return
    if op in ("read", "files") and len(canonical(data)) > 1 << 20:
        raise Fault("too_large")
    await _send(writer, _reply(rid, data))


async def _serve(ctx, reader, writer):
    from .politika import bind
    rid = None
    try:
        peer = ayar.peercred(writer.get_extra_info("socket"))
        request = await _wait(read_frame(reader), 5)
        _require(request.keys() == {"v", "rid", "op", "args"}
                 and _int(request["v"], 1, 1) and _uuid(request["rid"]))
        rid, op, args = request["rid"], request["op"], request["args"]
        validate(op, args)
        with bind(ctx):
            await _handle(ctx, peer, op, args, reader, writer, rid)
    except Exception as exc:
        fault = exc if isinstance(exc, Fault) else Fault("internal")
        if rid:
            with suppress(Fault, OSError):
                await _send(writer, _reply(rid, error=dict(code=fault.code, field=fault.field)))
    finally:
        writer.close()


async def listen(ctx: Context, fd: int) -> None:
    path = ctx.root / "run/kovan.sock"
    direct = fd == -1 and ctx.root != Path("/")
    if direct:
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.bind(str(path))
            path.chmod(0o660)
            sock.listen()
        except BaseException:
            sock.close()
            raise
    else:
        sock = ayar.activation(path, "kovan-istemci", fd)
    tasks = set()
    def start(reader, writer):
        task = asyncio.create_task(_serve(ctx, reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    try:
        async with await asyncio.start_unix_server(start, sock=sock):
            await ctx.stop.wait()
    finally:
        sock.close()
        if direct:
            path.unlink(missing_ok=True)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
