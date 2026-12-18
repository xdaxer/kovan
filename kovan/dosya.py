"""Özel kopyalar ve karantina. Disk hazırlığı işlem dışında, commit yalnız SQL."""

import asyncio
import ctypes
import hashlib
import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import AsyncIterator
from uuid import UUID, uuid4

from .depo import Store, directory
from .protokol import b64, unb64, validate_body, validate_data
from .sozlesme import Config, Effect, Fault, Obj, Raw, Tx

_context = ContextVar("kovan_files")
_MIB = 1024 * 1024


@contextmanager
def bind(store: Store, cfg: Config):
    """stage ve prepare çağrıları için yerel, göreve özgü bağlam."""
    token = _context.set((store, cfg))
    try:
        yield
    finally:
        _context.reset(token)


def _id(value):
    if not isinstance(value, str) or len(value) != 36:
        raise Fault("schema", "id")
    try:
        parsed = UUID(value)
    except ValueError:
        raise Fault("schema", "id") from None
    if parsed.version != 4 or str(parsed) != value:
        raise Fault("schema", "id")
    return value


@contextmanager
def _file(parent, name, flags=os.O_RDONLY):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or
                stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.geteuid()):
            raise Fault("storage")
        yield fd
    finally:
        os.close(fd)


def _move(parent, old, new):
    # Linux renameat2(RENAME_NOREPLACE) tek adımda, hedefin üzerine yazmadan.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(parent, os.fsencode(old), parent, os.fsencode(new), 1):
        raise OSError(ctypes.get_errno(), "renameat2")
    os.fsync(parent)


def _write(fd, raw, offset):
    view = memoryview(raw)
    while view:
        count = os.pwrite(fd, view, offset)
        if count <= 0:
            raise Fault("storage")
        offset += count
        view = view[count:]


class _Chunks:
    """IPC blokları ile tel parçaları farklı sınırlarla gelebilir."""
    def __init__(self, size):
        self.size = size
        self.pending = bytearray()
        self.hashes = bytearray()

    def update(self, raw):
        view = memoryview(raw)
        while view:
            n = min(len(view), self.size - len(self.pending))
            self.pending.extend(view[:n])
            view = view[n:]
            if len(self.pending) == self.size:
                self.flush()

    def flush(self):
        if self.pending:
            self.hashes.extend(hashlib.sha256(self.pending).digest())
            self.pending.clear()

    def save(self, store, row):
        self.flush()
        # Sınırlı önbellek. Düşen kayıtlar tam onay özetiyle yeniden doğrulanır.
        key = row["sha256"], self.size
        with store.disk_lock:
            cache = store.chunk_hashes
            if len(cache) >= 8:
                cache.pop(next(iter(cache)))
            cache[key] = bytes(self.hashes)


def _verify(fd, row, chunks=None):
    if os.fstat(fd).st_size != row["size"]:
        raise Fault("hash_mismatch")
    digest = hashlib.sha256()
    while block := os.read(fd, _MIB):
        digest.update(block)
        if chunks is not None:
            chunks.update(block)
    if digest.hexdigest() != row["sha256"]:
        raise Fault("hash_mismatch")


def verify_stage(root: Path, id: str, data: Obj) -> None:
    """Önizleme veya onaydan önce, Tx dışında çağrılır."""
    try:
        with directory(root, "giden") as parent, _file(parent, _id(id)) as fd:
            _verify(fd, data)
    except OSError:
        raise Fault("storage") from None


def _space(store, cfg, parent, size):
    if cfg is None:
        raise Fault("policy")
    limits = cfg.raw["dosya"]
    if size > limits["azami_mib"] * _MIB:
        raise Fault("too_large")
    reserved = store.write(lambda tx: tx.one("""
        SELECT coalesce(sum(size-next),0) AS reserved FROM files JOIN items USING(s,id)
        WHERE dir='in' AND files.state IN ('offered','transferring','verifying')""", ()))["reserved"]
    reserved += sum(store.uploads.values())
    fs = os.fstatvfs(parent)
    if fs.f_bavail * fs.f_frsize < reserved + size + limits["bosluk_mib"] * _MIB:
        raise Fault("storage", retryable=True)


def _reserve(store, cfg, parent, size, ticket):
    # Gelen teklifte aynı kilit _space öncesinden COMMIT sonuna dek tutulur.
    with store.disk_lock:
        _space(store, cfg, parent, size)
        store.uploads[ticket] = size


def _write_upload(store, ticket, fd, block, offset):
    _write(fd, block, offset)
    # Yazılmış baytlar fstatvfs ölçümüne zaten dahildir.
    with store.disk_lock:
        store.uploads[ticket] -= len(block)


def _release(store, ticket):
    with store.disk_lock:
        store.uploads.pop(ticket, None)


def _media(name, head):
    ext = Path(name).suffix.lower()
    if head.startswith(b"#!") or ext in {
        ".py", ".sh", ".bash", ".js", ".ts", ".rb", ".go", ".rs", ".java",
        ".c", ".h", ".cpp", ".cs", ".php", ".pl", ".lua", ".sql", ".ps1",
    }:
        return "application/octet-stream"
    if ext in (".jpg", ".jpeg") and head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if ext == ".png" and head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if ext == ".gif" and head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if ext == ".webp" and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if ext == ".mp4" and head[4:12] in (b"ftypisom", b"ftypmp41", b"ftypmp42"):
        return "video/mp4"
    return "application/octet-stream"


async def _disk(fn, *args):
    # İptalde iş parçacığı fd'yi bırakana kadar açık tut.
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def stage(source: AsyncIterator[Raw], meta: Obj) -> Obj:
    """Yerel meta: name, size, kod, çözülmüş thread ve isteğe bağlı id, sha256.
    Dönüşte id ile file.offer verisi ayrı alanlardır.
    """
    store, cfg = _context.get()
    fid = _id(meta.get("id", str(uuid4())))
    size = meta.get("size")
    if type(size) is not int or size < 0 or type(meta.get("kod", False)) is not bool:
        raise Fault("schema")
    data = dict(name=meta.get("name"), size=size, kind="code", sha256="0"*64,
                mime="application/octet-stream", thread=meta.get("thread"),
                chunk=cfg.raw["dosya"]["parca_kib"] * 1024)
    validate_data("file.offer", data)
    tmp = str(uuid4()) + ".tmp"
    ticket = object()
    chunks = _Chunks(data["chunk"])
    digest, head, offset = hashlib.sha256(), b"", 0
    try:
        with directory(store.root, "giden") as parent:
            await _disk(_reserve, store, cfg, parent, size, ticket)
            with _file(parent, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd:
                try:
                    async for block in source:
                        if type(block) is not bytes or not block:
                            raise Fault("schema")
                        if offset + len(block) > size:
                            raise Fault("too_large")
                        head += block[:16-len(head)]
                        digest.update(block)
                        chunks.update(block)
                        await _disk(_write_upload, store, ticket, fd, block, offset)
                        offset += len(block)
                    data["sha256"] = digest.hexdigest()
                    if offset != size or meta.get("sha256", data["sha256"]) != data["sha256"]:
                        raise Fault("hash_mismatch")
                    data["mime"] = _media(data["name"], head)
                    if not meta.get("kod") and data["mime"] != "application/octet-stream":
                        data["kind"] = "file"
                    await _disk(os.fsync, fd)
                    await _disk(chunks.save, store, data)
                    await _disk(_release, store, ticket)
                    ticket = None
                    try:
                        await _disk(_move, parent, tmp, fid)
                    except BaseException:
                        # İptal veya dizin fsync hatası rename sonrasında gelebilir.
                        if not _exists(parent, tmp):
                            await _disk(_unlink_copy, parent, fid, "out")
                        raise
                finally:
                    try:
                        os.unlink(tmp, dir_fd=parent)
                    except FileNotFoundError:
                        pass
    except FileExistsError:
        raise Fault("conflict") from None
    except OSError:
        raise Fault("storage", retryable=True) from None
    finally:
        if ticket is not None:
            await _disk(_release, store, ticket)
    return {"id": fid, "data": data}


def _lookup(tx, stream, fid):
    return tx.one("""SELECT files.*,dir FROM files JOIN items USING(s,id)
                     WHERE s=? AND id=?""", (stream, fid))


def _exists(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _restore(parent, row):
    """COMMIT öncesinde kalmış bir diski son kalıcı offset'e döndür."""
    fid = _id(row["id"])
    part, final = fid + ".part", fid + ".bin"
    if _exists(parent, final):
        if _exists(parent, part) or row["next"] != row["size"]:
            raise Fault("desync")
        with _file(parent, final) as fd:
            _verify(fd, row)
        _move(parent, final, part)
    if not _exists(parent, part):
        raise Fault("desync")
    with _file(parent, part, os.O_RDWR) as fd:
        size = os.fstat(fd).st_size
        if size < row["next"]:
            raise Fault("desync")
        if size > row["next"]:
            os.ftruncate(fd, row["next"])
            os.fdatasync(fd)


def _quarantine(parent, name):
    with _file(parent, name):
        _move(parent, name, str(uuid4()) + ".orphan")


def _prepare(store, cfg, body):
    kind, data, stream = body["type"], body["data"], body["stream"]
    validate_body(body)
    validate_data(kind, data)
    with directory(store.root, "gelen") as parent:
        if kind == "file.offer":
            fid = _id(body["id"])
            if store.write(lambda tx: tx.one("SELECT id FROM files WHERE id=?", (fid,))):
                raise Fault("policy")
            _space(store, cfg, parent, data["size"])
            part = fid + ".part"
            if _exists(parent, fid + ".bin"):
                raise Fault("desync")
            if _exists(parent, part):
                _quarantine(parent, part)
            with _file(parent, part, os.O_CREAT | os.O_EXCL | os.O_WRONLY) as fd:
                os.fsync(fd)
            os.fsync(parent)
            return dict(file_id=fid, next=0, complete=False)

        if kind not in ("file.chunk", "file.done"):
            raise Fault("schema")
        fid = _id(data["file_id"])
        row = store.write(lambda tx: _lookup(tx, stream, fid))
        if not row or row["dir"] != "in" or row["state"] != "transferring":
            raise Fault("unknown_ref")
        start = row["next"]
        _restore(parent, row)
        part = fid + ".part"
        if kind == "file.chunk":
            raw = unb64(data["bytes"])
            if data["offset"] != start or len(raw) != min(row["chunk"], row["size"]-start):
                raise Fault("bad_offset")
            with _file(parent, part, os.O_WRONLY) as fd:
                _write(fd, raw, start)
                os.fdatasync(fd)
            return dict(file_id=fid, next=start+len(raw), complete=False)

        if start != row["size"]:
            raise Fault("bad_offset")
        if data["size"] != start or data["sha256"] != row["sha256"]:
            raise Fault("hash_mismatch")
        with _file(parent, part) as fd:
            _verify(fd, row)
        _move(parent, part, fid + ".bin")
        return dict(file_id=fid, next=start, complete=True)


def prepare(body: Obj) -> Effect:
    store, cfg = _context.get()
    try:
        return Effect("accepted", _prepare(store, cfg, body))
    except OSError:
        return Effect("storage", {})
    except Fault as exc:
        return Effect(exc.code, {})


def commit(tx: Tx, body: Obj, effect: Effect) -> None:
    store, _ = _context.get()
    now = store.clock.wall_ms()
    stream, data = body["stream"], body["data"]
    if body["type"] == "file.offer":
        if effect.code != "accepted":
            return
        fid = body["id"]
        tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                      VALUES(?,?,'in','file.offer','transferring',?,?,'peer')""",
                   (stream, fid, data["thread"], now))
        tx.execute("""INSERT INTO files VALUES(?,?,?,?,?,?,?,?,0,'transferring',NULL,?)""",
                   (stream, fid, data["name"], data["mime"], data["kind"], data["size"],
                    data["chunk"], data["sha256"], now))
        return
    fid = data.get("file_id")
    if type(fid) is not str:
        return
    row = _lookup(tx, stream, fid)
    if not row or row["dir"] != "in" or row["state"] != "transferring":
        if effect.code == "accepted":
            raise Fault("desync")
        return
    state = "failed"
    if effect.code == "accepted":
        state = "complete" if effect.detail["complete"] else "transferring"
    tx.execute("UPDATE files SET state=?,next=?,updated=? WHERE s=? AND id=?",
               (state, effect.detail.get("next", row["next"]), now, stream, fid))
    tx.execute("""UPDATE items SET state=?,read_at=CASE WHEN ?='complete' THEN NULL ELSE read_at END
                  WHERE s=? AND id=?""", (state, state, stream, fid))


def next_step(store, row, offset):
    """Önceki adımın ACK'i kalıcılaştırılmadan sonraki parçayı hazırla."""
    fid = _id(row["id"])
    if offset == row["size"]:
        return "file.done", dict(file_id=fid, size=offset, sha256=row["sha256"])
    count = min(row["chunk"], row["size"] - offset)
    with directory(store.root, "giden") as parent, _file(parent, fid) as fd:
        with store.disk_lock:
            hashes = store.chunk_hashes.get((row["sha256"], row["chunk"]))
        if hashes is None:
            chunks = _Chunks(row["chunk"])
            _verify(fd, row, chunks)
            chunks.save(store, row)
            hashes = chunks.hashes
        if os.fstat(fd).st_size != row["size"]:
            raise Fault("storage")
        raw = os.pread(fd, count, offset)
        if len(raw) != count:
            raise Fault("storage")
    pos = offset // row["chunk"] * 32
    digest = hashlib.sha256(raw).digest()
    if digest != hashes[pos:pos+32]:
        raise Fault("hash_mismatch")
    return "file.chunk", dict(file_id=fid, offset=offset, bytes=b64(raw), sha256=digest.hex())


def _files(store, direction):
    last = ""
    while True:
        rows = store.write(lambda tx: tx.all("""
            SELECT files.* FROM files JOIN items USING(s,id)
            WHERE dir=? AND files.id>? ORDER BY files.id LIMIT 128""", (direction, last)))
        if not rows:
            return
        yield from rows
        last = rows[-1]["id"]


def _known_copy(store, direction, name):
    fid = _id(name.split(".")[0])
    if name not in ((fid,) if direction == "out" else (fid+".part", fid+".bin")):
        return False
    return store.write(lambda tx: tx.one("""
        SELECT 1 FROM files JOIN items USING(s,id) WHERE files.id=? AND dir=?
        AND files.state!='purged'""", (fid, direction)))


def recover(store):
    for subdir, direction in (("gelen", "in"), ("giden", "out")):
        with directory(store.root, subdir) as parent:
            for row in _files(store, direction):
                fid, state = _id(row["id"]), row["state"]
                if state == "purged":
                    _unlink_copy(parent, fid, direction)
                elif direction == "out":
                    if state not in ("failed", "complete"):
                        verify_stage(store.root, fid, row)
                else:
                    part, final = fid + ".part", fid + ".bin"
                    if _exists(parent, part) and _exists(parent, final):
                        raise Fault("desync")
                    if state == "complete":
                        with _file(parent, final) as fd:
                            _verify(fd, row)
                    elif state != "failed":
                        _restore(parent, row)
            with os.scandir(parent) as entries:
                for entry in entries:
                    name = entry.name
                    if not name.endswith(".orphan") and not _known_copy(store, direction, name):
                        _quarantine(parent, name)


def queue_step(tx, body):
    stream, kind, data = body["stream"], body["type"], body["data"]
    fid = body["id"] if kind == "file.offer" else data["file_id"]
    row = _lookup(tx, stream, fid)
    if not row or row["dir"] != "out" or row["step_id"] is not None:
        raise Fault("conflict")
    if kind == "file.offer":
        if row["state"] != "staged" or any(row[k] != data[k] for k in
                ("name", "mime", "kind", "size", "chunk", "sha256")):
            raise Fault("conflict")
        state = "offered"
    elif kind == "file.chunk":
        count = min(row["chunk"], row["size"]-row["next"])
        if (row["state"] != "transferring" or data["offset"] != row["next"]
                or len(unb64(data["bytes"])) != count):
            raise Fault("bad_offset")
        state = "transferring"
    else:
        if (row["state"] != "transferring" or row["next"] != row["size"] or
                data["size"] != row["size"] or data["sha256"] != row["sha256"]):
            raise Fault("conflict")
        state = "verifying"
    tx.execute("UPDATE files SET step_id=?,state=?,updated=? WHERE s=? AND id=?",
               (body["id"], state, body["ts"], stream, fid))


def match_ack(tx, step, data):
    fid = step["parent"] or step["id"]
    row = _lookup(tx, step["s"], fid)
    if not row or row["dir"] != "out" or row["step_id"] != step["id"]:
        return None
    expected = row["next"]
    if step["type"] == "file.chunk":
        expected = min(expected + row["chunk"], row["size"])
    if (data["file_id"] != fid or data["next"] != expected or
            data["complete"] != (step["type"] == "file.done")):
        return None
    return row


def acknowledge(tx, stream, fid, data, rejected, now):
    state = "failed" if rejected else ("complete" if data["complete"] else "transferring")
    changed = tx.execute("""UPDATE files SET step_id=NULL,state=?,next=coalesce(?,next),updated=?
                            WHERE s=? AND id=? AND step_id=?""",
                         (state, data.get("next"), now, stream, fid, data["ref"]["id"]))
    if changed != 1:
        raise Fault("desync")


def usage(root):
    sizes = {}
    try:
        for name in ("gelen", "giden"):
            with directory(root, name) as parent:
                with os.scandir(parent) as entries:
                    sizes[name] = sum(entry.stat(follow_symlinks=False).st_size
                                      for entry in entries if entry.is_file(follow_symlinks=False))
        return sizes
    except OSError:
        raise Fault("storage") from None


def _unlink_copy(parent, fid, direction):
    names = (fid,) if direction == "out" else (fid + ".part", fid + ".bin")
    for name in names:
        if _exists(parent, name):
            with _file(parent, name):
                os.unlink(name, dir_fd=parent)
            os.fsync(parent)


def discard_offer(root, fid):
    try:
        with directory(root, "gelen") as parent:
            name = _id(fid) + ".part"
            with _file(parent, name):
                os.unlink(name, dir_fd=parent)
            os.fsync(parent)
    except OSError:
        raise Fault("storage") from None


def copy_size(root, row) -> int:
    """Yerel Kovan kopyasının diskteki boyutu. Symlink izlenmez, yoksa 0."""
    fid = _id(row["id"])
    names = (fid,) if row["dir"] == "out" else (fid + ".part", fid + ".bin")
    total = 0
    try:
        with directory(root, "giden" if row["dir"] == "out" else "gelen") as parent:
            for name in names:
                try:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
    except OSError:
        raise Fault("storage") from None
    return total


def purge_copy(root, row):
    """Yalnız DB'de sahip kararı kalıcılaştıktan sonra çağrılır."""
    try:
        with directory(root, "giden" if row["dir"] == "out" else "gelen") as parent:
            _unlink_copy(parent, _id(row["id"]), row["dir"])
    except OSError:
        raise Fault("storage") from None
