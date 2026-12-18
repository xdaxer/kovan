"""Yön başına tek uçuş, kalıcı imzalı makbuz ve dosya adımı yönetimi."""

import asyncio
import threading
from typing import Callable
from uuid import uuid4

from . import dosya, kripto, telegram
from .depo import Store
from .protokol import (CONTROL, MAX_INT, MAX_PLAIN, b64, canonical, decode,
                       reference, unb64, validate_body, validate_data)
from .sozlesme import (PERMANENT, TEMPORARY, Config, Effect, Fault, Id, Identity,
                       Obj, Record, Remote, Tx)


def _pack(record):
    return canonical({"body": record.body, "sig": record.sig})


def _unpack(raw):
    return Record(**decode(raw, MAX_PLAIN))


def _known(tx, stream, mid):
    return tx.one("""
        SELECT m.thread,t.subject FROM messages m JOIN threads t ON t.s=m.s AND t.id=m.thread
        JOIN items i ON i.s=m.s AND i.id=m.id
        LEFT JOIN outbox o ON o.s=m.s AND o.id=m.id
        WHERE m.s=? AND m.id=? AND ((i.dir='in' AND i.state='accepted') OR
                                    (i.dir='out' AND o.state IN ('sent','acked')))""",
                  (stream, mid))


def _references(tx, stream, kind, mid, data):
    if kind == "relay.msg" and not _known(tx, stream, data["reply_to"]):
        raise Fault("unknown_ref")
    thread = data.get("thread")
    if thread is None:
        return
    if kind == "msg" and thread == mid:
        if data["reply_to"] is not None:
            raise Fault("unknown_ref")
        return
    root = _known(tx, stream, thread)
    if not root or root["thread"] != thread:
        raise Fault("unknown_ref")
    if kind == "msg":
        if data["subject"] != root["subject"]:
            raise Fault("schema")
        if data["reply_to"]:
            parent = _known(tx, stream, data["reply_to"])
            if not parent or parent["thread"] != thread:
                raise Fault("unknown_ref")


def _outgoing_message(tx, body):
    stream, mid, data = body["stream"], body["id"], body["data"]
    item = tx.one("SELECT created,thread FROM items WHERE s=? AND id=?", (stream, mid))
    if not item:
        return
    if item["thread"] != data["thread"]:
        raise Fault("conflict")
    if mid == data["thread"]:
        tx.execute("INSERT OR IGNORE INTO threads VALUES(?,?,?,?)",
                   (stream, mid, data["subject"], item["created"]))
    tx.execute("INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?)",
               (stream, mid, data["thread"], data["reply_to"], data["text"]))
    saved = tx.one("""SELECT m.thread,m.reply_to,m.text,t.subject FROM messages m
                      JOIN threads t ON t.s=m.s AND t.id=m.thread WHERE m.s=? AND m.id=?""",
                   (stream, mid))
    if saved != data:
        raise Fault("conflict")


class Delivery:
    def __init__(self, store: Store, me: Identity, peer: Remote,
                 apply_incoming: Callable[[Tx, Obj, Effect], None], cfg: Config | None = None):
        self.store, self.me, self.peer = store, me, peer
        self.cfg, self.apply_incoming = cfg, apply_incoming
        self._confirm_lock = threading.Lock()
        stream = store.query("stream", {})
        if (not stream or stream["local_kid"] != me.kid or stream["peer_kid"] != peer.kid):
            raise Fault("auth")
        pair = (me.kid, peer.kid) if stream["mode"] == "server" else (peer.kid, me.kid)
        self.s = kripto.stream_id(*pair)
        if stream["s"] != self.s:
            raise Fault("auth")

    def _active(self, tx):
        row = tx.one("SELECT * FROM streams WHERE s=?", (self.s,))
        if not row or row["state"] != "active":
            raise Fault("closed")
        return row

    def _freeze(self, tx, code):
        tx.execute("UPDATE streams SET state='frozen',reason=? WHERE s=? AND state='active'",
                   (code, self.s))
        tx.execute("INSERT INTO events(s,kind,created) VALUES(?,'fault',?)",
                   (self.s, self.store.clock.wall_ms()))
        # İstisnayı ancak kilit kalıcılaştıktan sonra yükselt.
        return Fault(code)

    def _sign(self, kind, data, seq=0, mid=None):
        if kind in CONTROL:
            validate_data(kind, data)
        return kripto.sign(self.me, dict(v=1, stream=self.s, src=self.me.kid,
                           dst=self.peer.kid, type=kind, id=mid or str(uuid4()),
                           seq=seq, ts=self.store.clock.wall_ms(), data=data))

    def _verify(self, record, control):
        body = record.body
        validate_body(body)
        if ((body["type"] in CONTROL) != control or body["stream"] != self.s or
                body["src"] != self.peer.kid or body["dst"] != self.me.kid):
            raise Fault("auth")
        kripto.verify_record(self.peer, record)
        if len(_pack(record)) > MAX_PLAIN:
            raise Fault("too_large")
        if control:
            validate_data(body["type"], body["data"])

    def check_references(self, tx, kind, id, data):
        _references(tx, self.s, kind, id, data)

    def enqueue(self, tx: Tx, kind: str, id: Id, data: Obj) -> Record:
        seq = self._active(tx)["tx_next"]
        if seq >= MAX_INT:
            raise Fault("desync")
        if kind in CONTROL or not id:
            raise Fault("schema")
        validate_data(kind, data)
        _references(tx, self.s, kind, id, data)
        if tx.one("""SELECT 1 FROM inbox WHERE s=? AND id=?
                     UNION ALL SELECT 1 FROM outbox WHERE s=? AND id=?
                     UNION ALL SELECT 1 FROM items WHERE s=? AND id=? AND (dir!='out' OR type!=?)""",
                  (self.s, id, self.s, id, self.s, id, kind)):
            raise Fault("conflict")
        record = self._sign(kind, data, seq, id)
        body = record.body
        parent = data.get("file_id") or data.get("call_id")
        if kind.startswith("file."):
            dosya.queue_step(tx, body)
        elif kind == "msg":
            _outgoing_message(tx, body)
        tx.execute("""INSERT INTO outbox(s,seq,id,type,body,sig,digest,state,tries,parent)
                      VALUES(?,?,?,?,?,?,?,'queued',0,?)""",
                   (self.s, seq, id, kind, canonical(body), unb64(record.sig, 64),
                    reference(body)["digest"], parent))
        tx.execute("UPDATE streams SET tx_next=tx_next+1 WHERE s=?", (self.s,))
        tx.execute("UPDATE items SET state='queued' WHERE s=? AND id=?", (self.s, id))
        return record

    def next_record(self) -> Record | None:
        def take(tx):
            self._active(tx)
            row = tx.one("""SELECT * FROM outbox WHERE s=? AND state IN ('queued','sent')
                            ORDER BY seq LIMIT 1""", (self.s,))
            if not row:
                return None
            body = decode(row["body"], MAX_PLAIN)
            if (reference(body) != {k: row[k] for k in ("seq", "id", "digest")} or
                    body["stream"] != self.s or body["type"] != row["type"] or
                    body["src"] != self.me.kid or body["dst"] != self.peer.kid):
                return self._freeze(tx, "desync")
            tx.execute("""UPDATE outbox SET state='sent',tries=tries+1,last_try=?
                          WHERE s=? AND seq=?""", (self.store.clock.wall_ms(), self.s, row["seq"]))
            tx.execute("""UPDATE items SET state='sent' WHERE s=? AND id=? AND state='queued'""",
                       (self.s, row["id"]))
            return Record(body, b64(row["sig"]))

        result = self.store.write(take)
        if isinstance(result, Fault):
            raise result
        return result

    def _probe(self, tx, ref):
        expected = self._active(tx)["rx_next"]
        mid, seq = ref["id"], ref["seq"]
        rows = tx.all("""SELECT id,seq,digest,receipt FROM inbox
                         WHERE s=? AND (id=? OR seq=?)""", (self.s, mid, seq))
        if rows:
            if len(rows) == 1 and all(rows[0][key] == value for key, value in ref.items()):
                return _unpack(rows[0]["receipt"])
            return self._freeze(tx, "conflict")
        if tx.one("""SELECT 1 FROM outbox WHERE s=? AND id=?
                     UNION ALL SELECT 1 FROM items WHERE s=? AND id=?""",
                  (self.s, mid, self.s, mid)):
            return self._freeze(tx, "conflict")
        if seq < expected or expected >= MAX_INT:
            return self._freeze(tx, "desync")
        if seq > expected:
            return self._sign("nack", dict(ref=ref, code="gap", expected=expected))
        return None

    async def receive(self, record: Record) -> Record:
        return await asyncio.to_thread(self._receive, record)

    def _receive(self, record):
        self._verify(record, False)
        body = record.body
        ref, kind = reference(body), body["type"]
        with self.store.disk_lock, dosya.bind(self.store, self.cfg):
            result = self.store.write(lambda tx: self._probe(tx, ref))
            if not result:
                try:
                    if kind == "file.offer":
                        validate_data(kind, body["data"])
                        self.store.write(lambda tx: self.check_references(
                            tx, kind, body["id"], body["data"]))
                    if kind.startswith("file."):
                        effect = dosya.prepare(body)
                    else:
                        validate_data(kind, body["data"])
                        effect = Effect("accepted", {})
                except Fault as exc:
                    effect = Effect(exc.code, {})
                result = self.store.write(lambda tx: self._accept(tx, record, ref, effect))
                if (kind == "file.offer" and effect.code == "accepted"
                        and isinstance(result, Record) and result.body["type"] == "nack"):
                    dosya.discard_offer(self.store.root, body["id"])
            if isinstance(result, Fault):
                raise result
            return result

    def _accept(self, tx, record, ref, effect):
        prior = self._probe(tx, ref)
        if prior:
            return prior
        body, mid, seq = record.body, ref["id"], ref["seq"]
        kind = body["type"]
        is_file = kind.startswith("file.")
        if effect.code == "accepted":
            # Geri çağrı ret bildirirse kısmi uygulama değişikliklerini saklama.
            tx.execute("SAVEPOINT incoming", ())
            try:
                _references(tx, self.s, kind, mid, body["data"])
                if is_file:
                    dosya.commit(tx, body, effect)
                self.apply_incoming(tx, body, effect)
            except Fault as exc:
                tx.execute("ROLLBACK TO incoming", ())
                effect = Effect(exc.code, {})
            tx.execute("RELEASE incoming", ())

        if effect.code == "accepted":
            receipt = self._sign("file.ack" if is_file else "ack", dict(ref=ref, **effect.detail))
            outcome = "accepted"
        elif effect.code in PERMANENT:
            if is_file:
                dosya.commit(tx, body, effect)
            tx.execute("INSERT INTO events(s,kind,item_id,created) VALUES(?,'fault',?,?)",
                       (self.s, mid, self.store.clock.wall_ms()))
            receipt = self._sign("nack", dict(ref=ref, code=effect.code, expected=seq+1))
            outcome = "rejected"
        elif effect.code in ("busy", "storage"):
            return self._sign("nack", dict(ref=ref, code=effect.code, expected=seq))
        elif effect.code in ("conflict", "desync"):
            return self._freeze(tx, effect.code)
        else:
            raise Fault("internal")

        tx.execute("INSERT INTO inbox VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (self.s, seq, mid, kind, ref["digest"],
                    None if outcome == "rejected" or kind == "file.chunk" else canonical(body),
                    unb64(record.sig, 64),
                    _pack(receipt), self.store.clock.wall_ms(), outcome))
        tx.execute("UPDATE streams SET rx_next=rx_next+1 WHERE s=?", (self.s,))
        return receipt

    def _match(self, tx, receipt):
        self._active(tx)
        kind, data = receipt.body["type"], receipt.body["data"]
        if kind == "error":
            if data["code"] in ("conflict", "desync"):
                return self._freeze(tx, data["code"])
            raise Fault("internal")
        ref = data["ref"]
        rows = tx.all("SELECT * FROM outbox WHERE s=? AND (id=? OR seq=?)",
                      (self.s, ref["id"], ref["seq"]))
        if not rows:
            raise Fault("unknown_ref")
        row = rows[0]
        if len(rows) != 1 or any(row[k] != value for k, value in ref.items()):
            return self._freeze(tx, "conflict")
        temporary = kind == "nack" and data["code"] in TEMPORARY
        if row["receipt"] is not None:
            if temporary:
                raise Fault("unknown_ref")
            if row["receipt"] != _pack(receipt):
                return self._freeze(tx, "conflict")
            return None
        if row["state"] != "sent":
            raise Fault("unknown_ref")
        if temporary:
            if data["code"] == "gap" and not tx.one(
                    "SELECT 1 FROM outbox WHERE s=? AND seq=? AND receipt IS NULL",
                    (self.s, data["expected"])):
                return self._freeze(tx, "desync")
            return None
        if kind != "nack" and (kind == "file.ack") != row["type"].startswith("file."):
            return self._freeze(tx, "conflict")
        if kind == "file.ack":
            file = dosya.match_ack(tx, row, data)
            if not file:
                return self._freeze(tx, "conflict")
            return file
        return row

    def confirm(self, receipt: Record) -> None:
        self._verify(receipt, True)
        with self._confirm_lock:
            row = self.store.write(lambda tx: self._match(tx, receipt))
            if isinstance(row, Fault):
                raise row
            if row is None:
                return
            step = None
            body = receipt.body
            if body["type"] == "file.ack" and not body["data"]["complete"]:
                try:
                    step = dosya.next_step(self.store, row, body["data"]["next"])
                except OSError:
                    raise Fault("storage") from None
            result = self.store.write(lambda tx: self._finish(tx, receipt, step))
            if isinstance(result, Fault):
                raise result
            if isinstance(result, str):
                # DB'de purged kalıcı. Silme kesilirse recover() başlangıçta tamamlar.
                try:
                    dosya.purge_copy(self.store.root, {"id": result, "dir": "out"})
                except Fault:
                    pass

    def _finish(self, tx, receipt, step):
        matched = self._match(tx, receipt)
        if matched is None or isinstance(matched, Fault):
            return matched
        body = receipt.body
        data = body["data"]
        seq = data["ref"]["seq"]
        row = tx.one("SELECT id,type,parent FROM outbox WHERE s=? AND seq=?", (self.s, seq))
        mid = row["parent"] or row["id"]
        rejected = body["type"] == "nack"
        state = "rejected" if rejected else "acked"
        tx.execute("""UPDATE outbox SET state=?,receipt=?,
                      body=CASE WHEN type='file.chunk' THEN NULL ELSE body END WHERE s=? AND seq=?""",
                   (state, _pack(receipt), self.s, seq))
        now = self.store.clock.wall_ms()
        sender_copy = None
        if row["type"].startswith("file."):
            dosya.acknowledge(tx, self.s, mid, data, rejected, now)
            if step:
                self.enqueue(tx, step[0], str(uuid4()), step[1])
            if row["type"] != "file.offer":
                state = None
            if (row["type"] == "file.done" and not rejected and data["complete"] is True
                    and self.cfg is not None and self.cfg.raw["dosya"].get("gonderilen_sil")):
                # Yalnız alıcının tam SHA-256 doğrulamasını imzalayan complete=true makbuzu.
                if tx.execute("""UPDATE files SET state='purged',updated=?
                                 WHERE s=? AND id=? AND state='complete'""", (now, self.s, mid)):
                    tx.execute("UPDATE items SET state='purged' WHERE s=? AND id=?", (self.s, mid))
                    tx.execute("""INSERT INTO audit(s,item_id,uid,action,time,code)
                                  VALUES(?,?,NULL,'purge',?,'sender-copy')""", (self.s, mid, now))
                    sender_copy = mid
        elif row["type"] in ("tool.call", "tool.result"):
            if not rejected:
                state = "accepted" if row["type"] == "tool.call" else "closed"
            tx.execute("""UPDATE calls SET state=? WHERE s=? AND id=? AND state!='completed'""",
                       (state, self.s, mid))
        if state:
            tx.execute("""UPDATE items SET state=? WHERE s=? AND id=? AND state!='completed'""",
                       (state, self.s, mid))
        tx.execute("INSERT INTO events(s,kind,item_id,created) VALUES(?,'delivery',?,?)",
                   (self.s, None if row["type"] in ("tool.list", "relay.msg") else mid, now))
        if not rejected:
            telegram.queue_peer(tx, self.cfg, self.s, row["type"], mid, now)
        return sender_copy

    def recover(self) -> None:
        with self.store.disk_lock:
            self.store.write(self._active)
            try:
                dosya.recover(self.store)
            except OSError:
                raise Fault("storage") from None
