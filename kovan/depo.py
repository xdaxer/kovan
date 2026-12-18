"""Tek SQLite bağlantısı. İşlem gövdeleri eşzamanlıdır ve başka işlem açamaz."""

import os
import secrets
import sqlite3
import stat
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable

from .protokol import MAX_PLAIN, decode, unb64, validate_body, validate_data
from .sozlesme import PERMANENT, Clock, Fault, Obj, Tx


@contextmanager
def directory(root: Path, subdir: str = ""):
    """Sabit hizmet dizinlerini symlink izlemeden aç."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    path = root.absolute() / "var/lib/kovan" / subdir
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            if part == "..":
                raise Fault("storage")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Fault("storage")
        yield fd
    finally:
        os.close(fd)


class _Tx:
    def __init__(self, db):
        self._db = db
        self._owner = threading.get_ident()

    def _run(self, sql, params):
        if self._db is None or self._owner != threading.get_ident():
            raise Fault("closed")
        return self._db.execute(sql, params)

    def one(self, sql: str, params: tuple) -> Obj | None:
        row = self._run(sql, params).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql: str, params: tuple) -> list[Obj]:
        return [dict(row) for row in self._run(sql, params)]

    def execute(self, sql: str, params: tuple) -> int:
        return self._run(sql, params).rowcount


def _check(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise Fault("storage")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise Fault("storage")
    # Pozitif ve benzersiz sıralarda sayı ve en büyük değer tüm aralığı kanıtlar.
    if db.execute("""
        SELECT s FROM streams AS t WHERE
            tx_next-1 != (SELECT count(*) FROM outbox WHERE s=t.s) OR
            tx_next-1 != (SELECT coalesce(max(seq),0) FROM outbox WHERE s=t.s) OR
            rx_next-1 != (SELECT count(*) FROM inbox WHERE s=t.s) OR
            rx_next-1 != (SELECT coalesce(max(seq),0) FROM inbox WHERE s=t.s) OR
            (SELECT min(seq) FROM outbox WHERE s=t.s AND receipt IS NULL) <
            (SELECT max(seq) FROM outbox WHERE s=t.s AND receipt IS NOT NULL)
        LIMIT 1""").fetchone():
        raise Fault("desync")
    # Parça gövdeleri silinse bile her terminal makbuz kendi satırına bağlı kalmalı.
    for stream, src, dst, mid, seq, digest, kind, raw, rejected in db.execute("""
        SELECT s,local_kid,peer_kid,id,seq,digest,type,receipt,outcome='rejected'
        FROM inbox JOIN streams USING(s)
        UNION ALL
        SELECT s,peer_kid,local_kid,id,seq,digest,type,receipt,o.state='rejected'
        FROM outbox o JOIN streams USING(s) WHERE receipt IS NOT NULL"""):
        try:
            signed = decode(raw, MAX_PLAIN)
            body = signed.get("body")
            validate_body(body)
            unb64(signed.get("sig"), 64)
            data = body["data"]
            validate_data(body["type"], data)
        except Fault:
            raise Fault("desync") from None
        ack = "file.ack" if kind.startswith("file.") else "ack"
        if (signed.keys() != {"body", "sig"} or body["stream"] != stream or
                body["src"] != src or body["dst"] != dst or
                body["type"] != ("nack" if rejected else ack) or
                data.get("ref") != dict(id=mid, seq=seq, digest=digest) or
                (rejected and data["code"] not in PERMANENT)):
            raise Fault("desync")


def _queue_schema(table):
    schema = Path(__file__).with_name("sema.sql").read_text(encoding="utf-8")
    return schema[schema.index("CREATE TABLE " + table):].split(";", 1)[0]


def _check_queues(db, legacy):
    for table in ("inbox", "outbox"):
        expected = _queue_schema(table)
        if legacy == "f1":
            expected = expected.replace(" OR outcome='rejected'", "")
        if legacy in ("f1", "t2"):
            expected = expected.replace("'relay.msg',", "")
        if db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone() != (expected,):
            raise Fault("schema", table)


def _check_jobs(db, legacy=False):
    items = _queue_schema("items")
    jobs = _queue_schema("auto_jobs")
    if legacy:
        items = items.replace("'relay.msg',", "")
        jobs = """CREATE TABLE auto_jobs (
    s TEXT NOT NULL REFERENCES streams(s) ON DELETE RESTRICT, trigger_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','running','done','skipped','failed')),
    lease TEXT, uid INTEGER, started INTEGER, policy_rev TEXT NOT NULL, catalog_rev TEXT,
    action_id TEXT, reason TEXT, created INTEGER NOT NULL, PRIMARY KEY(s,trigger_id),
    UNIQUE(s,action_id), FOREIGN KEY(s,trigger_id) REFERENCES items(s,id) ON DELETE RESTRICT
)"""
    for table, expected in (("items", items), ("auto_jobs", jobs)):
        if db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone() != (expected,):
            raise Fault("schema", table)


_LOCAL_TABLES = ("notices", "thread_tokens", "auto_halts", "decisions")


def _check_local(db):
    # v1.1 yerel tabloları. Tel kayıtlarını ve kuyrukları etkilemez.
    for table in _LOCAL_TABLES:
        if db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone() != (
                _queue_schema(table),):
            raise Fault("schema", table)


def migrate_talimat(root: Path) -> None:
    """T2/T3 veritabanını çevrimdışı yükselt. Eski işleri ve öğe numaralarını koru."""
    _migrate(root, "t4")


def migrate_yerel(root: Path) -> None:
    """v1.0 veritabanına v1.1 yerel tablolarını ekle. Yalnız çevrimdışı, kovand hesabıyla.

    Bildirim kuyruğu yeni türlerle yeniden kurulur. Mevcut bildirimler korunur.
    Tel protokolü, kuyruklar ve öğe numaraları değişmez.
    """
    _migrate(root, "v11")


def _upgrade_local(db):
    db.execute("BEGIN IMMEDIATE")
    db.execute("ALTER TABLE notices RENAME TO old_notices")
    db.execute(_queue_schema("notices"))
    db.execute("""INSERT INTO notices(key,kind,item_n,day,state,tries,retry_at)
                  SELECT key,kind,item_n,day,state,tries,retry_at FROM old_notices""")
    db.execute("DROP TABLE old_notices")
    db.execute("CREATE INDEX notices_retry ON notices(state,retry_at)")
    for table in _LOCAL_TABLES[1:]:
        db.execute(_queue_schema(table))
    _check_local(db)


def _upgrade_jobs(db):
    # items'a bağlı FK'ler eski tablo adına yönelmemeli. COMMIT öncesi tümünü denetle.
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("PRAGMA legacy_alter_table=ON")
    db.execute("BEGIN IMMEDIATE")
    db.execute("ALTER TABLE auto_jobs RENAME TO old_jobs")
    db.execute("ALTER TABLE items RENAME TO old_items")
    db.execute(_queue_schema("items"))
    db.execute("INSERT INTO items SELECT * FROM old_items")
    db.execute("DELETE FROM sqlite_sequence WHERE name='items'")
    db.execute("UPDATE sqlite_sequence SET name='items' WHERE name='old_items'")
    db.execute(_queue_schema("auto_jobs"))
    db.execute("""INSERT INTO auto_jobs SELECT *,trigger_id,'auto',NULL,NULL,NULL
                  FROM old_jobs ORDER BY rowid""")
    db.execute("DROP TABLE old_jobs")
    db.execute("DROP TABLE old_items")
    db.execute("CREATE INDEX items_read ON items(s,dir,read_at,n)")
    db.execute("CREATE INDEX items_thread ON items(s,thread,n)")
    db.execute("CREATE INDEX jobs_state ON auto_jobs(s,state,created)")
    db.execute("CREATE INDEX jobs_trigger ON auto_jobs(s,trigger_id,lease)")
    db.execute("CREATE UNIQUE INDEX running_job ON auto_jobs(state) WHERE state='running'")
    _check_jobs(db)


def migrate_inbox(root: Path) -> None:
    _migrate(root, "f1")


def migrate_relay(root: Path) -> None:
    """İki kuyrukta relay.msg desteği. Yalnız çevrimdışı, kovand hesabıyla."""
    _migrate(root, "t2")


def _migrate(root, legacy):
    with closing(_connect(root, False, legacy)) as db, directory(root) as parent:
        name = "kovan.db.pre-" + legacy
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        if legacy == "v11" and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='thread_tokens'").fetchone():
            return  # _connect tüm yerel tabloları doğruladı.
        try:
            os.close(os.open(name, flags, 0o600, dir_fd=parent))
        except FileExistsError:
            if legacy != "v11":
                raise
            # Önceki denemenin yedeğini değiştirmeden güncel DB'yi yeniden yedekle.
            name += "." + secrets.token_hex(8)
            os.close(os.open(name, flags, 0o600, dir_fd=parent))
        with closing(sqlite3.connect(root / "var/lib/kovan" / name)) as backup:
            db.backup(backup)
            _check(backup)
        os.fsync(parent)
        db.row_factory = None
        if legacy == "t4":
            _upgrade_jobs(db)
        elif legacy == "v11":
            _upgrade_local(db)
        else:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE inbox RENAME TO old_inbox")
            db.execute(_queue_schema("inbox"))
            db.execute("""INSERT INTO inbox SELECT s,seq,id,type,digest,
                       CASE WHEN outcome='accepted' THEN body END,sig,receipt,received,outcome
                       FROM old_inbox""")
            db.execute("DROP TABLE old_inbox")
            db.execute("CREATE INDEX inbox_type ON inbox(s,type,seq)")
            db.execute("ALTER TABLE outbox RENAME TO old_outbox")
            db.execute(_queue_schema("outbox"))
            db.execute("INSERT INTO outbox SELECT * FROM old_outbox")
            db.execute("DROP TABLE old_outbox")
            db.execute("CREATE INDEX outbox_state ON outbox(s,state,seq)")
            _check_queues(db, False)
        _check(db)
        db.execute("COMMIT")


def _connect(root, create, legacy=False):
    path = root.absolute() / "var/lib/kovan/kovan.db"
    with directory(root) as parent:
        if create:
            names = os.listdir(parent)
            if any(path.name + suffix in names for suffix in ("-wal", "-shm", "-journal")):
                raise Fault("conflict")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            os.close(os.open(path.name, flags, 0o600, dir_fd=parent))
            os.fsync(parent)
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                info = os.stat(path.name + suffix, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise Fault("storage")
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                             isolation_level=None, check_same_thread=False)
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] != (0 if create else 1):
            raise Fault("schema", "user_version")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=FULL")
        if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
            raise Fault("storage")
        if create:
            db.executescript(Path(__file__).with_name("sema.sql").read_text(encoding="utf-8"))
        if (db.execute("PRAGMA foreign_keys").fetchone() != (1,) or
                db.execute("PRAGMA synchronous").fetchone() != (2,) or
                db.execute("PRAGMA user_version").fetchone() != (1,)):
            raise Fault("storage")
        _check_queues(db, legacy)
        if legacy in (False, "t4", "v11"):
            _check_jobs(db, legacy == "t4")
        if not legacy:
            _check_local(db)
        elif legacy == "v11" and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name IN ('thread_tokens','auto_halts','decisions')"
        ).fetchone():
            _check_local(db)
        _check(db)
        db.row_factory = sqlite3.Row
        return db
    except BaseException:
        db.close()
        raise


class Store:
    def __init__(self, root, clock, db):
        self.root, self.clock, self._db = root, clock, db
        self._lock = threading.RLock()
        self.disk_lock = threading.Lock()
        self.uploads = {}
        self.chunk_hashes = {}

    @classmethod
    def create(cls, root: Path, clock: Clock) -> "Store":
        """Yalnız çevrimdışı ilk anahtar üretiminde."""
        return cls._load(root, clock, True)

    @classmethod
    def open(cls, root: Path, clock: Clock) -> "Store":
        return cls._load(root, clock, False)

    @classmethod
    def _load(cls, root, clock, create):
        try:
            return cls(root, clock, _connect(root, create))
        except FileExistsError:
            raise Fault("conflict") from None
        except (OSError, sqlite3.Error):
            raise Fault("storage") from None

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def write(self, fn: Callable[[Tx], object]) -> object:
        with self._lock:
            db = self._db
            if db is None:
                raise Fault("closed")
            if db.in_transaction:
                raise Fault("conflict")
            tx = _Tx(db)
            try:
                db.execute("BEGIN IMMEDIATE")
                result = fn(tx)
                try:
                    db.execute("COMMIT")
                except sqlite3.Error:
                    # Belirsiz COMMIT sonrasında aynı bağlantıda yeniden deneme.
                    self.close()
                    raise Fault("storage") from None
                return result
            except sqlite3.OperationalError as exc:
                busy = getattr(exc, "sqlite_errorcode", None) in (5, 6)
                raise Fault("busy" if busy else "storage", retryable=True) from None
            finally:
                tx._db = None
                if self._db is not None and db.in_transaction:
                    db.rollback()

    def query(self, op: str, args: Obj) -> Obj:
        """Yerel durum ve olay okuma. RPC yetkilendirmesi uygulama katmanında."""
        def read(tx):
            if op == "stream":
                return tx.one("SELECT * FROM streams WHERE state='active'", ()) or {}
            if op == "status":
                return tx.one("""
                    SELECT s,mode,local_kid,peer_kid,state,reason,tx_next,rx_next,
                    (SELECT count(*) FROM outbox WHERE s=t.s AND receipt IS NULL) AS queued,
                    (SELECT max(seq) FROM outbox WHERE s=t.s AND state='acked') AS last_ack,
                    (SELECT count(*) FROM items WHERE s=t.s AND state IN ('draft','pending_owner'))
                    AS pending, (SELECT coalesce(max(n),0) FROM events) AS imlec
                    FROM streams AS t WHERE state!='retired'
                    ORDER BY state='active' DESC, created DESC LIMIT 1""", ()) or {}
            if op == "events":
                after = args.get("after", 0)
                if type(after) is not int or not 0 <= after < 2**63:
                    raise Fault("schema", "after")
                # Öğe alanları yalnız yerel sıra, yön ve tür. İçerik okunmaz.
                return {"items": tx.all("""
                    SELECT e.n AS cursor,e.kind,e.item_id,e.created,
                    i.n AS item_n,i.dir AS item_dir,i.type AS item_type FROM events e
                    LEFT JOIN items i ON i.s=e.s AND i.id=e.item_id
                    WHERE e.n>? ORDER BY e.n LIMIT 100""", (after,))}
            raise Fault("schema", "op")

        return self.write(read)
