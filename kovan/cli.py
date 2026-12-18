"""Kovan insan ve JSON istemcisi. Dosya yolları yerel kalır."""

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import sys
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, ayar, ipc, kripto
from .telegram import short_code
from .protokol import canonical, decode
from .sozlesme import Clock, Fault, Obj
from kovan.sozlesme import SERVICE_USER

ROOT = Path("/")
EXIT = {"schema": 2, "usage": 2, "policy": 3, "forbidden": 3, "limit": 3,
        "unknown_ref": 4, "not_found": 4, "conflict": 5, "stale_catalog": 5,
        "closed": 6, "timeout": 6, "busy": 6, "gap": 6, "uncertain": 6,
        "auth": 7, "hash_mismatch": 7, "bad_offset": 7, "desync": 7, "config": 7,
        "storage": 8, "too_large": 8, "interrupt": 130}
PREFIX = "| veri | "
TIMES = {"created", "changed", "approved", "started", "updated", "time", "read_at",
         "last_try", "received", "retry_at", "ts", "last_ack_at"}


def _json(obj):
    # JSON'un kısa kontrol kaçışlarını da Unicode kaçışlarına genişlet.
    raw = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    escapes = dict(zip("bfnrt", (8, 12, 10, 13, 9)))
    def replace(match):
        key = match[0][1]
        return f"\\u{escapes[key]:04x}" if key in escapes else match[0]
    return re.sub(r"\\.", replace, raw)


def _lines(data, key=""):
    if isinstance(data, dict) and data:
        for k, v in data.items():
            yield from _lines(v, f"{key}.{k}" if key else k)
    elif isinstance(data, list) and data:
        for index, value in enumerate(data):
            yield from _lines(value, f"{key}[{index}]")
    else:
        if (key.split(".")[-1] in TIMES and type(data) is int
                and "args" not in key.split(".") and "schema" not in key.split(".")):
            data = datetime.fromtimestamp(data // 1000, timezone.utc).replace(
                microsecond=data % 1000 * 1000).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if not isinstance(data, str):
            data = json.dumps(data)
        yield key, data


def _frame(data, width):
    border = f"+-- KOVAN {secrets.token_hex(16)} --+"
    yield border
    space = max(1, width - len(PREFIX) - 3) if width else None
    for key, value in _lines(data):
        marker, chunk, used = "> ", [], 0
        line = key + ' = "' + value + '"'
        for i, char in enumerate(line):
            if char == "\n":
                yield PREFIX + marker + "".join(chunk) if chunk else PREFIX
                marker, chunk, used = "! ", [], 0
                continue
            cat, east = unicodedata.category(char), unicodedata.east_asian_width(char)
            if char == "\\":
                token = "\\\\"
            elif (char in "|+" or char == '"' and i not in (len(key)+3, len(line)-1)
                  or cat in ("Cc", "Cf", "Cs", "Zl", "Zp")
                  or width and (cat.startswith("M") or east == "A"
                                or (width < 60 and not char.isascii()))):
                code = ord(char)
                token = (f"\\x{code:02x}" if code < 256 else f"\\u{code:04x}"
                         if code <= 65535 else f"\\U{code:08x}")
            else:
                token = char
            for c in token:
                cells = 2 if unicodedata.east_asian_width(c) in "WF" else 1
                if space and used + cells > space:
                    yield PREFIX + marker + "".join(chunk)
                    marker, chunk, used = "~ ", [], 0
                chunk.append(c)
                used += cells
        yield PREFIX + marker + "".join(chunk)
    yield border


def _with_code(item):
    if "id" in item:
        return dict(item, kod=short_code(item["id"]))
    return item


def render(data: Obj, json_mode: bool) -> str:
    # Yalnız dış öğeyi genişlet. Niyet, içerik ve onay özeti aynen kalır.
    data = _with_code(data)
    for key in ("items", "bizden", "karsidan"):
        if type(data.get(key)) is list:
            data = dict(data, **{key: [_with_code(item) for item in data[key]]})
    if json_mode:
        return _json(dict(v=1, ok=True, data=data))
    width = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
    trusted = {k: data[k] for k in ("n", "id", "job_id", "kod", "peer_kid", "ozet") if k in data}
    content = {k: v for k, v in data.items() if k not in trusted}
    frames = [content, trusted] if content and trusted else [data]
    return "\n".join(line for frame in frames for line in _frame(frame, width))


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise Fault("usage")


def _number(value):
    if not re.fullmatch("[0-9]{1,16}", value):
        raise Fault("schema")
    return int(value)


def _id(value):
    if ipc._uuid(value):
        return value
    n = _number(value)
    if not 0 < n <= 2**53 - 1:
        raise Fault("schema", "id")
    return n


def _parser():
    root = _Parser(prog="kovan")
    root.add_argument("--json", action="store_true", help="Tek satır JSON")
    root.add_argument("--version", action="version", version=f"kovan {__version__} (protokol 1)")
    main = root.add_subparsers(required=True)

    def add(parent, name, op, *positions):
        cmd = parent.add_parser(name)
        cmd.set_defaults(op=op)
        for key in positions:
            cmd.add_argument(key, type=_id if key in ("id", "konu") else str)
        return cmd

    def group(name):
        return main.add_parser(name).add_subparsers(required=True)

    add(main, "durum", "status")
    reply = add(main, "telegram-yanit", "telegram.reply")
    reply.description = "Sahibin talimatını ajana iletir. Yanıtı ajan yazar ve gönderebilir."
    reply.add_argument("--kimden", choices=("sahip", "es"), required=True)
    target = reply.add_mutually_exclusive_group(required=True)
    target.add_argument("--n", type=_number)
    target.add_argument("--kod")
    reply.add_argument("--stdin", action="store_true", required=True)
    read = add(main, "oku", "read")
    read.add_argument("--hepsi", action="store_true")
    read.add_argument("--isaretleme", action="store_true")
    draft = group("taslak")
    msg = add(draft, "mesaj", "draft.msg")
    msg.add_argument("--baslik", required=True)
    text = msg.add_mutually_exclusive_group(required=True)
    text.add_argument("--metin")
    text.add_argument("--stdin", action="store_true")
    msg.add_argument("--yanit", type=_id)
    tool = add(draft, "arac", "draft.call", "name")
    tool.add_argument("--parametre", required=True)
    file = add(draft, "dosya", "draft.file", "yol")
    file.add_argument("--kod", action="store_true")
    for cmd in (read, msg, tool, file):
        cmd.add_argument("--konu", type=_id)
        if cmd is not read:
            cmd.add_argument("--otomatik", action="store_true")
    add(main, "onizle", "preview", "id")
    add(main, "onayla", "approve", "id").add_argument("--ozet", required=True)
    add(main, "iptal", "cancel", "id")
    add(main, "araclar", "tools").add_argument("--karsi", action="store_true")
    files = group("dosya")
    for cmd in (read, add(files, "liste", "files")):
        cmd.add_argument("--sonra", type=_number, default=0)
        cmd.add_argument("--adet", type=_number, default=20)
    add(files, "al", "fetch", "id", "hedef")
    clean = add(files, "temizle", "purge")
    clean.add_argument("--onizle", action="store_true", help="Silmeden boşalacak alanı göster")
    purge = clean.add_mutually_exclusive_group(required=True)
    purge.add_argument("id", type=_id, nargs="?")
    purge.add_argument("--once", type=_number, metavar="GUN")
    purge.add_argument("--gonderilen", action="store_true", default=None,
                       help="Yalnız complete=true doğrulanmış giden Kovan kopyaları")
    config = group("ayar")
    add(config, "goster", "config")
    add(config, "dogrula", "validate").add_argument("--dosya")
    keys = group("anahtar")
    add(keys, "uret", "generate").add_argument("--yenile", action="store_true")
    add(keys, "goster", "public")
    pin = add(keys, "es-ekle", "pin", "belge")
    pin.add_argument("--ed-fp", required=True)
    pin.add_argument("--x-fp", required=True)
    pin.add_argument("--yenile", action="store_true")
    listen = add(main, "dinle", "watch")
    cursor = listen.add_mutually_exclusive_group()
    cursor.add_argument("--imlec", type=_number, help="Olay imleci (events.n), dahil değil")
    cursor.add_argument("--sonra", type=_number, help=argparse.SUPPRESS)
    listen.add_argument("--bir", action="store_true")
    listen.add_argument("--bekle", type=_number)
    listen.add_argument("--tur", action="append", choices=ipc.EVENT_KINDS)
    listen.add_argument("--yon", choices=("in", "out"))
    auto = group("oto")
    add(auto, "durum", "auto.status")
    add(auto, "devam", "auto.resume", "id")
    add(auto, "ac", "enable")
    add(auto, "kapat", "disable")
    add(auto, "olcum-sifirla", "auto.unhalt").description = (
        "Ölçüm alınamadığı için duran otomasyonu sahip kararıyla yeniden serbest bırakır.")
    threads = group("konu")
    for cmd in (add(threads, "liste", "threads"),):
        cmd.add_argument("--sonra", type=_number, default=0)
        cmd.add_argument("--adet", type=_number, default=20)
    add(threads, "disa-aktar", "export", "konu", "hedef").description = (
        "Sahip talepli Markdown dışa aktarımı. Dosya 0600 olur, imza kanıtı değildir.")
    add(main, "gundem", "agenda").add_argument("--kisa", action="store_true")
    trace = add(main, "teslim", "trace").add_mutually_exclusive_group(required=True)
    trace.add_argument("id", type=_id, nargs="?")
    trace.add_argument("--kod")
    add(main, "izinler", "permissions")
    decisions = group("karar")
    listing = add(decisions, "liste", "decisions")
    listing.add_argument("--durum", choices=ipc.DECISIONS)
    listing.add_argument("--sonra", type=_number, default=0)
    listing.add_argument("--adet", type=_number, default=20)
    add(decisions, "isaretle", "decision.set", "id").add_argument("durum", choices=ipc.DECISIONS)
    return root


@contextmanager
def _parent(path):
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise Fault("schema", "hedef")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open("/", flags)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _publish(path, replace=False, group=None):
    with _parent(path) as parent:
        if not replace:
            # İsimsiz inode'a yalnız bu açık fd üzerinden çakışmasız ad ver.
            fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as target:
                yield target
                target.flush()
                os.fsync(fd)
                os.link(f"/proc/self/fd/{fd}", path.name, dst_dir_fd=parent, follow_symlinks=True)
                os.fsync(parent)
            return
        tmp = ".kovan-" + secrets.token_hex(16)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        moved = False
        try:
            with os.fdopen(fd, "wb") as target:
                if group is not None:
                    os.fchown(fd, 0, group)
                    os.fchmod(fd, 0o640)
                yield target
                target.flush()
                os.fsync(fd)
            os.replace(tmp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            moved = True
        finally:
            if not moved:
                os.unlink(tmp, dir_fd=parent)
            os.fsync(parent)


async def _upload(args):
    path = Path(args.pop("yol")).absolute()
    with _parent(path) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Fault("storage")
        return await ipc.upload(dict(args, name=path.name, size=info.st_size), source)


def _stdin(limit):
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) > limit:
        raise Fault("too_large")
    return raw


async def _number_for_code(code):
    if not re.fullmatch("[0-9a-f]{6}", code):
        raise Fault("schema", "kod")
    found = None
    after = 0
    while after is not None:
        page = await ipc.call("read", dict(hepsi=True, isaretleme=True, sonra=after, adet=100))
        for item in page["items"]:
            if short_code(item["id"]) == code:
                if found is not None:
                    raise Fault("conflict", "kod")
                found = item
        after = page["next"]
    if found is None or found["type"] != "msg":
        raise Fault("not_found", "kod")
    return found["n"]


def _visible(text):
    """Markdown kod bloğu içinde de görünmez karakter kalmasın. LF korunur."""
    out = []
    for char in text:
        cat = unicodedata.category(char)
        if char == "\\":
            out.append("\\\\")
        elif char != "\n" and cat in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            code = ord(char)
            out.append(f"\\x{code:02x}" if code < 256 else f"\\u{code:04x}"
                       if code <= 65535 else f"\\U{code:08x}")
        else:
            out.append(char)
    return "".join(out)


def _fenced(text):
    # Kod bloğunda bağlantı, HTML, vurgu ve başlık yorumlanmaz. Çit içerikteki en uzun
    # ters tırnak dizisinden uzun olduğundan içerik bloğu erken kapatamaz.
    text = _visible(text)
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _iso(ms):
    return datetime.fromtimestamp(ms // 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def export_markdown(pages, now_ms):
    """Güvenilir alanlar yalnız yerel n, kod, yön, zaman ve imza durumu. Metin hep çitte."""
    head = pages[0]["konu"]
    items = [item for page in pages for item in page["items"]]
    counts = {}
    for item in items:
        counts[item["imza"]] = counts.get(item["imza"], 0) + 1
    lines = ["# Kovan konu dışa aktarımı", "", "> " + pages[0]["not"], "",
             f"- Konu kodu: {short_code(head['id'])} (yerel #{head['n']})",
             f"- Dışa aktarım: {_iso(now_ms)}",
             f"- Mesaj: {len(items)}",
             "- İmza durumu: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())), "",
             "## Konu başlığı", "", _fenced(head["baslik"]), "", "## Mesajlar", ""]
    for item in items:
        side = "gelen" if item["dir"] == "in" else "giden"
        lines.append(f"### #{item['n']} · {side} · {_iso(item['created'])} · "
                     f"kod {short_code(item['id'])} · imza {item['imza']}")
        if item["reply_to"]:
            lines.append(f"Yanıtladığı: kod {short_code(item['reply_to'])}")
        lines += ["", _fenced(item["text"]), ""]
    lines += ["> " + pages[0]["not"], ""]
    return "\n".join(lines)


async def _export(args):
    path = Path(args.pop("hedef")).absolute()
    pages, after = [], 0
    while after is not None:
        page = await ipc.call("export", dict(konu=args["konu"], sonra=after))
        pages.append(page)
        after = page["next"]
    raw = export_markdown(pages, Clock().wall_ms()).encode()
    with _publish(path) as target:
        os.fchmod(target.fileno(), 0o600)
        target.write(raw)
    counts = {}
    for item in (i for page in pages for i in page["items"]):
        counts[item["imza"]] = counts.get(item["imza"], 0) + 1
    return dict(yol=str(path), bayt=len(raw), mesaj=sum(counts.values()), imza=counts,
                izin="0600", **{"not": pages[0]["not"]})


async def _execute(op, args, json_mode):
    def output(data):
        print(render(data, json_mode), flush=True)

    if op == "purge":
        args = {k: v for k, v in args.items() if v is not None}
        if args.pop("onizle"):
            op = "purge.preview"
    if op == "trace":
        args = {k: v for k, v in args.items() if v is not None}
    if op == "decisions":
        args = {k: v for k, v in args.items() if v is not None}
    if op == "agenda" and not args["kisa"]:
        args.pop("kisa")
    if op in ("draft.msg", "telegram.reply"):
        if args.pop("stdin"):
            args["metin"] = _stdin(65536).decode()
    if op == "telegram.reply":
        code = args.pop("kod")
        if code is not None:
            args["n"] = await _number_for_code(code)
    if op == "draft.call":
        raw = args["parametre"]
        args["parametre"] = decode(_stdin(262144) if raw == "-" else raw.encode(), 262144, False)
    if op == "watch":
        if args["sonra"] is not None:
            # oku --sonra öğe numarası, dinle imleci olay numarasıdır. Eski ad korunur.
            print("uyarı: dinle --sonra kullanımdan kalkıyor, --imlec kullanın "
                  "(olay imleci, öğe numarası değil)", file=sys.stderr, flush=True)
        cursor = args["imlec"] if args["imlec"] is not None else args["sonra"]
        kinds = list(dict.fromkeys(args["tur"])) if args["tur"] else None
        opts = dict(sonra=cursor, bir=args["bir"], bekle=args["bekle"], tur=kinds,
                    yon=args["yon"])
        ipc.validate(op, {k: v for k, v in opts.items() if v is not None})
        async def listen():
            async with ipc.watch(cursor, kinds, args["yon"]) as events:
                async for event in events:
                    view = {k: v for k, v in asdict(event).items()
                            if v is not None or k == "item_id"}
                    if event.item_id is not None:
                        view["kod"] = short_code(event.item_id)
                    output(view)
                    if args["bir"]:
                        break
        await asyncio.wait_for(listen(), args["bekle"])
        return
    if op == "export":
        output(await _export(args))
        return
    if op == "draft.file":
        data = await _upload(args)
    elif op == "fetch":
        path = Path(args.pop("hedef"))
        with _publish(path) as target:
            data = await ipc.fetch(args, target)
    elif (op in ("generate", "pin", "enable", "disable") or args.get("dosya") is not None
          or (op in ("validate", "public") and os.geteuid() == 0)):
        data = await _admin(op, args, ROOT)
    else:
        if op == "validate":
            args.pop("dosya")
        data = await ipc.call(op, args)
    output(data)
    if op == "read" and not args["isaretleme"]:
        items = [{"n": i["n"], "version": i["version"]} for i in data["items"] if i["dir"] == "in" or i.get("state") == "completed"]
        if items:
            try:
                await ipc.call("mark", {"items": items})
            except Fault as exc:
                # Başarı satırı zaten yazıldı. İkinci bir JSON nesnesi basma.
                if json_mode:
                    raise SystemExit(EXIT.get(exc.code, 1)) from None
                raise


def read_identity(root):
    from .depo import directory
    with directory(root, "keys") as parent:
        fd = os.open("kimlik.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise Fault("auth")
            return kripto.identity_from_bytes(source.read(65537))


def _offline(root, op, args):
    """Yalnız kalıcı olarak kovan hesabına geçtikten sonra."""
    from .depo import Store
    path = root / "var/lib/kovan/keys/kimlik.json"
    clock = Clock()
    if op == "generate":
        renew = args["yenile"]
        if os.path.lexists(path) != renew:
            raise Fault("conflict")
        me = kripto.generate()
        store = Store.open(root, clock) if renew else Store.create(root, clock)
        try:
            if renew:
                store.write(lambda tx: tx.execute(
                    "UPDATE streams SET state='retired' WHERE state!='retired'", ()))
            with _publish(path, replace=renew) as target:
                target.write(kripto.identity_bytes(me))
        finally:
            store.close()
        return kripto.public(me)

    me = read_identity(root)
    if op == "public":
        return kripto.public(me)
    store = Store.open(root, clock)
    try:
        def rotate(tx):
            active = tx.one("SELECT * FROM streams WHERE state!='retired'", ())
            if op == "retire":
                if tx.one("SELECT 1 FROM streams WHERE s=? AND state='retired'", (args["s"],)):
                    raise Fault("conflict")
                if active and active["s"] != args["s"]:
                    if not args["yenile"]:
                        raise Fault("conflict")
                    tx.execute("UPDATE streams SET state='retired' WHERE s=?", (active["s"],))
                return {}
            if not active and op == "activate":
                tx.execute("""INSERT INTO streams(s,local_kid,peer_kid,mode,tx_next,rx_next,state,created)
                           VALUES(?,?,?,?,1,1,'active',?)""",
                           (args["s"], me.kid, args["kid"], args["mode"], clock.wall_ms()))
            elif (not active or active["s"] != args["s"] or active["local_kid"] != me.kid
                  or active["state"] != "active"):
                raise Fault("conflict")
            return {}
        return store.write(rotate)
    finally:
        store.close()


def _child(root, op, args):
    account = pwd.getpwnam(SERVICE_USER)
    if not account.pw_uid or not account.pw_gid:
        raise Fault("auth")
    read, write = os.pipe()
    pid = os.fork()
    if not pid:
        try:
            os.close(read)
            os.setgroups([])
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)
            os.umask(0o077)
            try:
                result = {"data": _offline(root, op, args)}
            except Fault as exc:
                result = {"code": exc.code}
            except OSError:
                result = {"code": "storage"}
            os.write(write, canonical(result))
        finally:
            os._exit(0)
    os.close(write)
    try:
        raw = os.read(read, 4096)
    finally:
        os.close(read)
        os.waitpid(pid, 0)
    if not raw:
        raise Fault("internal")
    result = decode(raw, 4096)
    if "code" in result:
        raise Fault(result["code"])
    return result["data"]


def _write_config(root, raw, old_rev):
    path = root / "etc/kovan/ayarlar.json"
    ayar._validate(raw)
    with _publish(path, replace=True, group=ayar.SYSTEM.gid(SERVICE_USER)) as target:
        target.write(canonical(raw))
        if ayar.load(root).rev != old_rev:
            raise Fault("conflict")
    return hashlib.sha256(canonical(raw)).hexdigest()


def _pair(root, remote, renew):
    local = _child(root, "public", {})
    if local["ed_public"] == remote["ed_public"] or local["x_public"] == remote["x_public"]:
        raise Fault("auth")
    client = (root / "etc/systemd/system/kovand.service.d/client.conf").is_file()
    a, b = local["kid"], remote["kid"]
    return dict(mode="client" if client else "server", kid=b, yenile=renew,
                s=kripto.stream_id(b, a) if client else kripto.stream_id(a, b))


def _manage(root, op, args):
    if op in ("generate", "pin") and os.path.lexists(root / "run/kovan.sock"):
        raise Fault("conflict")
    if op in ("generate", "public"):
        return _child(root, op, args)
    if op == "validate" and args["dosya"] is not None:
        from .araclar import read_catalog
        raw = ayar.read_json(Path(args["dosya"]).absolute(), "ayarlar")
        ayar._validate(raw)
        read_catalog(root / "etc/kovan/araclar.json", raw["otomatik"]["kasa"])
        if raw["telegram"]["acik"]:
            ayar._secret(root / "etc/kovan/telegram.json")
        rev = hashlib.sha256(canonical(raw)).hexdigest()
    else:
        cfg = ayar.load(root)
        raw, rev = cfg.raw, cfg.rev
    if op == "validate":
        peer = ayar.remote(raw["es"])
        if peer:
            pair = _pair(root, dict(raw["es"], kid=peer.kid), False)
            _child(root, "check", pair)
        return {"valid": True, "rev": rev}
    if op == "pin":
        with open(args["belge"], "rb") as doc:
            bundle = decode(doc.read(65537), 65536, False)
        peer = kripto.pin(bundle, args["ed_fp"], args["x_fp"])
        old = ayar.remote(raw["es"])
        if old and old != peer and not args["yenile"]:
            raise Fault("conflict")
        pair = _pair(root, bundle, args["yenile"])
        _child(root, "retire", pair)
        if peer != old:
            for key in ("ed_public", "x_public", "ed_fp", "x_fp"):
                raw["es"][key] = bundle[key]
            rev = _write_config(root, raw, rev)
        _child(root, "activate", pair)
        return {"kid": peer.kid, "rev": rev}
    raw["otomatik"]["acik"] = op == "enable"
    return {"rev": _write_config(root, raw, rev), "acik": op == "enable"}


async def _admin(op, args, root):
    if os.geteuid() != 0:
        raise Fault("policy")
    with _parent(root / "etc/kovan/ayarlar.json") as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            data = _manage(root, op, args)
        except Fault as exc:
            if exc.code in ("schema", "policy") and op != "generate":
                raise Fault("config", exc.field) from None
            raise
        if op in ("enable", "disable"):
            async def verify():
                while True:
                    try:
                        if (await ipc.call("admin.rev", {})).get("rev") == data["rev"]:
                            return
                    except Fault:
                        pass
                    await asyncio.sleep(0.1)
            try:
                await asyncio.wait_for(verify(), 5)
            except asyncio.TimeoutError:
                raise Fault("uncertain") from None
        return data


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in argv
    if argv[-1:] == ["--json"]:
        argv.insert(0, argv.pop())
    try:
        if json_mode and ("--help" in argv or "-h" in argv or "--version" in argv):
            import io
            from contextlib import redirect_stdout
            with redirect_stdout(io.StringIO()) as output:
                try:
                    _parser().parse_args(argv)
                except SystemExit as exc:
                    if exc.code:
                        raise
            print(render({"text": output.getvalue()}, True))
            return 0
        args = vars(_parser().parse_args(argv))
        args.pop("json")
        asyncio.run(_execute(args.pop("op"), args, json_mode))
        return 0
    except SystemExit as exc:
        return exc.code
    except KeyboardInterrupt:
        fault = Fault("interrupt")
    except Fault as exc:
        fault = exc
    except UnicodeError:
        fault = Fault("schema")
    except FileExistsError:
        fault = Fault("conflict")
    except (asyncio.TimeoutError, TimeoutError):
        fault = Fault("timeout")
    except OSError:
        fault = Fault("storage")
    except Exception:
        fault = Fault("internal")
    code = EXIT.get(fault.code, 1)
    if fault.code == "auth" and fault.field in ("peer", "op"):
        code = 3
    error = dict(code=fault.code, field=fault.field)
    if json_mode:
        print(_json(dict(v=1, ok=False, error=error)))
    else:
        print("\n".join(_frame(error, None)), file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
