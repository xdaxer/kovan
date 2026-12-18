"""Yerel RPC ve doğrulanmış eş kayıtlarının işlem içindeki etkileri."""

import asyncio
import os
import shutil
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

from . import araclar, ayar, dosya, gorunum, ipc, kripto, politika
from .protokol import canonical, decode, validate_data
from .sozlesme import Context, Effect, Fault, Obj, Peer, Tx


def _item(tx, s, key):
    row = tx.one("SELECT * FROM items WHERE s=? AND (id=? OR n=?)", (s, key, key))
    if not row:
        raise Fault("unknown_ref")
    return row


def event(tx, ctx, kind, id=None, notify=False):
    s = ctx.delivery.s
    n = _item(tx, s, id)["n"] if notify else None
    politika._event(tx, s, kind, id, ctx.clock.wall_ms(), ctx.cfg, n=n)


def catalog(tx, ctx, direction, data):
    s = ctx.delivery.s
    tools = canonical(data["tools"])
    if direction == "in":
        # Bekleyenleri iptal et. Çalışan işin kirası yalnız ölçüm için sürer.
        tx.execute("""UPDATE auto_jobs SET reason='policy',
                   state=CASE WHEN state='pending' THEN 'skipped' ELSE state END
                   WHERE s=? AND kind='auto' AND state IN ('pending','running')
                   AND NOT EXISTS (SELECT 1 FROM catalogs
                                   WHERE s=? AND dir='in' AND rev=? AND tools=?)""",
                   (s, s, data["rev"], tools))
    tx.execute("""INSERT OR REPLACE INTO catalogs VALUES(?,?,?,?,?)""",
               (s, direction, data["rev"], tools, ctx.clock.wall_ms()))


def call_state(tx, s, id, state):
    tx.execute("UPDATE calls SET state=? WHERE s=? AND id=?", (state, s, id))
    tx.execute("UPDATE items SET state=? WHERE s=? AND id=?", (state, s, id))


def result(tx, ctx, id, outcome):
    s, rid = ctx.delivery.s, str(uuid4())
    if isinstance(outcome, str):
        outcome = dict(call_id=id, status=outcome, stdout="", stderr="", exit=None, ms=0, cut=False)
    if outcome["call_id"] != id or not tx.execute("""UPDATE calls SET result_id=?,result=?
            WHERE s=? AND id=? AND result_id IS NULL""", (rid, canonical(outcome), s, id)):
        raise Fault("conflict")
    ctx.delivery.enqueue(tx, "tool.result", rid, outcome)
    call_state(tx, s, id, "result_queued")
    event(tx, ctx, "result", id)


def _call(tx, ctx, id, data):
    s, cfg = ctx.delivery.s, ctx.cfg
    plan = araclar.plan(ctx.catalog, data)
    tx.execute("""INSERT INTO calls(s,id,name,rev,args,state) VALUES(?,?,?,?,?,'received')""",
               (s, id, data["name"], data["rev"], canonical(data["args"])))
    frozen = dict(data, **asdict(plan))
    digest = politika.freeze(tx, s, id, "run_call", frozen, os.geteuid(), cfg)
    tx.execute("UPDATE calls SET plan_digest=? WHERE s=? AND id=?", (digest, s, id))
    event(tx, ctx, "call", id, True)
    try:
        politika.debit(tx, id, "run_call", cfg, ctx.clock.wall_ms())
    except Fault as exc:
        if exc.code != "policy":
            raise
        call_state(tx, s, id, "pending_owner")
        event(tx, ctx, "approval", id, True)
    else:
        call_state(tx, s, id, "ready")


def apply_incoming(tx: Tx, body: Obj, effect: Effect) -> None:
    ctx = politika.current()
    if ctx.fault or ctx.stop.is_set():
        raise Fault("busy")
    s, id, kind = body["stream"], body["id"], body["type"]
    data, now = body["data"], ctx.clock.wall_ms()
    if kind in ("msg", "tool.call"):
        tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                   VALUES(?,?,'in',?,'accepted',?,?,'peer')""", (s, id, kind, data["thread"], now))
    if kind == "msg":
        if data["thread"] == id:
            tx.execute("INSERT INTO threads VALUES(?,?,?,?)", (s, id, data["subject"], now))
        tx.execute("INSERT INTO messages VALUES(?,?,?,?,?)",
                   (s, id, data["thread"], data["reply_to"], data["text"]))
        event(tx, ctx, "message", id, True)
        politika.schedule(tx, body, ctx.cfg, now)
    elif kind == "relay.msg":
        if ctx.mode != "client":
            raise Fault("policy")
        if ctx.cfg.raw["telegram"]["es_aktarim"]:
            politika.telegram_reply(tx, data["reply_to"], data["text"], None)
        else:
            thread = _item(tx, s, data["reply_to"])["thread"]
            tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
                       VALUES(?,?,'in','relay.msg','accepted',?,?,'peer')""", (s, id, thread, now))
            event(tx, ctx, "approval", id)
    elif kind == "tool.list":
        catalog(tx, ctx, "in", data)
    elif kind == "tool.call":
        _call(tx, ctx, id, data)
    elif kind == "tool.result":
        call = data["call_id"]
        if not tx.execute("""UPDATE calls SET result_id=?,result=?,state='completed'
                WHERE s=? AND id=? AND state IN ('queued','accepted') AND result_id IS NULL
                AND EXISTS(SELECT 1 FROM outbox WHERE s=? AND id=? AND state IN ('sent','acked'))""",
                (id, canonical(data), s, call, s, call)):
            raise Fault("unknown_ref")
        tx.execute("UPDATE items SET state='completed',read_at=NULL WHERE s=? AND id=?", (s, call))
        event(tx, ctx, "result", call, True)
    elif kind == "file.offer":
        event(tx, ctx, "delivery", id)
    elif kind == "file.done":
        event(tx, ctx, "file", data["file_id"], True)


def _thread(tx, s, key):
    row = _item(tx, s, key)
    if not tx.one("SELECT 1 FROM threads WHERE s=? AND id=?", (s, row["id"])):
        raise Fault("unknown_ref")
    return row["id"]


def _draft(tx, ctx, peer, op, args):
    s, cfg, now = ctx.delivery.s, ctx.cfg, ctx.clock.wall_ms()
    auto = args.get("otomatik", False)
    id = str(uuid4())
    thread = _thread(tx, s, args["konu"]) if args.get("konu") else None
    if op == "draft.msg":
        action, parent = "send_msg", None
        if args.get("yanit"):
            item = _item(tx, s, args["yanit"])
            if item["type"] != "msg" or thread and thread != item["thread"]:
                raise Fault("unknown_ref")
            parent, thread = item["id"], item["thread"]
        data = dict(subject=args["baslik"], text=args["metin"], thread=thread or id, reply_to=parent)
    elif op == "draft.call":
        action = "send_call"
        cat = politika._catalog(tx, s, "in")
        data = dict(name=args["name"], args=args["parametre"], rev=cat["rev"], thread=thread)
        politika._tool(cat, data)
    else:
        action = "send_file"
        id, data = args["staged"]["id"], args["staged"]["data"]
        if data["thread"] != thread:
            raise Fault("conflict")
    kind = politika.KINDS[action]
    validate_data(kind, data)
    ctx.delivery.check_references(tx, kind, id, data)
    tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
               VALUES(?,?,'out',?,'draft',?,?,?)""",
               (s, id, kind, data["thread"], now, "auto" if auto else "human"))
    if action == "send_call":
        tx.execute("""INSERT INTO calls(s,id,name,rev,args,state) VALUES(?,?,?,?,?,'draft')""",
                   (s, id, data["name"], data["rev"], canonical(data["args"])))
    elif action == "send_file":
        tx.execute("""INSERT INTO files VALUES(?,?,?,?,?,?,?,?,0,'staged',NULL,?)""",
                   (s, id, data["name"], data["mime"], data["kind"], data["size"],
                    data["chunk"], data["sha256"], now))
    politika.freeze(tx, s, id, action, data, peer.uid, cfg)
    if auto:
        return politika.automatic(tx, id, peer, cfg)
    event(tx, ctx, "approval", id)
    return politika.preview(tx, id, cfg)


def _cancel(tx, ctx, peer, row):
    s, id = row["s"], row["id"]
    if row["dir"] == "in":
        if row["state"] != "pending_owner":
            raise Fault("conflict")
        result(tx, ctx, id, "denied")
    else:
        if row["state"] != "draft":
            raise Fault("conflict")
        if not tx.one("SELECT 1 FROM drafts WHERE s=? AND id=? AND author=?", (s, id, peer.uid)):
            raise Fault("policy")
        tx.execute("UPDATE items SET state='cancelled' WHERE s=? AND id=?", (s, id))
        tx.execute("UPDATE calls SET state='cancelled' WHERE s=? AND id=?", (s, id))
        tx.execute("UPDATE files SET state='failed',updated=? WHERE s=? AND id=?",
                   (ctx.clock.wall_ms(), s, id))
        event(tx, ctx, "delivery", id)
    return dict(id=id, n=row["n"], state=_item(tx, s, id)["state"])


def _content(tx, s, row):
    id = row["id"]
    if row["type"] == "relay.msg":
        relay = tx.one("SELECT body FROM inbox WHERE s=? AND id=?", (s, id))
        return decode(relay["body"], 524288)["data"]
    if row["type"] == "msg":
        msg = politika._message(tx, s, id)
        if msg:
            return msg
        draft = tx.one("SELECT intent FROM drafts WHERE s=? AND id=?", (s, id))
        return decode(draft["intent"], 524288)["data"]
    if row["type"] == "tool.call":
        call = tx.one("SELECT name,rev,args,result FROM calls WHERE s=? AND id=?", (s, id))
        call["args"] = decode(call["args"], 16384)
        if call["result"]:
            call["result"] = decode(call["result"], 262144)
        return call
    return tx.one("""SELECT name,mime,kind,size,chunk,sha256,next,state FROM files
                   WHERE s=? AND id=?""", (s, id))


def _page(tx, s, args, files, owner):
    limit = args.get("adet", 20)
    thread = _thread(tx, s, args["konu"]) if args.get("konu") else None
    rows = tx.all("""SELECT n,id,type,dir,state,created,thread,read_at,
        (SELECT max(e.n) FROM events e WHERE e.s=i.s AND e.item_id=i.id) AS version
        FROM items i WHERE s=? AND n>? AND (? IS NULL OR thread=?)
        AND (? OR type<>'relay.msg')
        AND (? OR (read_at IS NULL AND (dir='in' OR state='completed')))
        AND (?=0 OR type='file.offer') ORDER BY n LIMIT ?""",
        (s, args.get("sonra", 0), thread, thread, owner, files or args.get("hepsi", False), files, limit+1))
    page, size = [], 64
    for row in rows[:limit]:
        content = _content(tx, s, row)
        if files:
            row.update(content)
        else:
            row["content"] = content
        size += len(canonical(row)) + 1
        if size > 1 << 20:
            break
        page.append(row)
    return {"items": page, "next": page[-1]["n"] if len(rows) > len(page) else None}


def _auto_status(tx, ctx):
    auto = ctx.cfg.raw["otomatik"]
    day = datetime.fromtimestamp(ctx.clock.wall_ms() // 1000, timezone.utc).date().isoformat()
    counts = tx.one("""SELECT count(*) FILTER (WHERE state='pending') AS pending,
                     count(*) FILTER (WHERE state='pending' AND kind='talimat') AS pending_talimat,
                     count(*) FILTER (WHERE state='running') AS running FROM auto_jobs""", ())
    used = tx.one("SELECT used FROM auto_days WHERE day=?", (day,))
    used = used["used"] if used else 0
    scope = ayar.automation(ctx.cfg.raw)
    expired = politika.expired(ctx.cfg, ctx.clock.wall_ms())
    halted = ctx.delivery is not None and politika.halted(tx, ctx.delivery.s)
    reason = None
    if not auto["acik"]:
        reason = "disabled"
    elif halted:
        reason = "olcum"
    elif expired:
        reason = "bitis"
    elif used >= auto["gunluk_sinir"]:
        reason = "limit"
    try:
        politika.check_clock(ctx.clock)
        if tx.one("SELECT 1 FROM meta WHERE key='last_wall_ms' AND CAST(value AS INTEGER)>?",
                  (ctx.clock.wall_ms(),)):
            reason = "clock"
    except Fault:
        reason = "clock"
    return dict(acik=auto["acik"], izinler=auto["izinler"], day=day, used=used,
                limit=auto["gunluk_sinir"], konu_tur_siniri=auto["konu_tur_siniri"],
                kapsam=scope["kapsam"], konular=len(scope["konular"]), bitis=scope["bitis"],
                suresi_doldu=expired, olcum_durmasi=halted,
                konu_token_butcesi=scope["konu_token_butcesi"], reason=reason, **counts)


def mark_purged(tx, ctx, rows, uid, code):
    """DB kararı önce kalıcılaşır. Kopya silme COMMIT sonrasında, kesintide recover() ile."""
    s, now = ctx.delivery.s, ctx.clock.wall_ms()
    for row in rows:
        fid = row["id"]
        tx.execute("UPDATE files SET state='purged',updated=? WHERE s=? AND id=?", (now, s, fid))
        tx.execute("UPDATE items SET state='purged' WHERE s=? AND id=?", (s, fid))
        tx.execute("INSERT INTO audit(s,item_id,uid,action,time,code) VALUES(?,?,?,'purge',?,?)",
                   (s, fid, uid, now, code))
        event(tx, ctx, "delivery", fid)
    return rows


def _purge(tx, ctx, args, peer):
    rows = gorunum.purge_rows(tx, ctx.delivery.s, args, ctx.clock.wall_ms())
    return mark_purged(tx, ctx, rows, peer.uid, "approved")


def retention(tx, ctx):
    """dosya.saklama_gun > 0 ise tamamlanmış aktarımların yerel kopyaları. Aksi hâlde hiçbiri."""
    days = ctx.cfg.raw["dosya"].get("saklama_gun", 0)
    if not days or ctx.delivery is None:
        return []
    rows = gorunum.retention_rows(tx, ctx.delivery.s, days, ctx.clock.wall_ms())
    return mark_purged(tx, ctx, rows, None, "retention")


def _operation(tx, ctx, peer, op, args):
    cfg, s, now = ctx.cfg, ctx.delivery.s, ctx.clock.wall_ms()
    if not tx.one("SELECT 1 FROM streams WHERE s=? AND state='active'", (s,)):
        raise Fault("closed")
    if op.startswith("draft."):
        return _draft(tx, ctx, peer, op, args)
    if op == "telegram.reply":
        if not cfg.raw["telegram"]["acik"]:
            raise Fault("policy", "telegram.acik")
        parent = _item(tx, s, args["n"])["id"]
        if args["kimden"] == "sahip":
            return politika.telegram_reply(tx, parent, args["metin"], peer)
        if args["kimden"] != "es" or ctx.mode != "server":
            raise Fault("policy")
        id = str(uuid4())
        data = dict(reply_to=parent, text=args["metin"])
        ctx.delivery.enqueue(tx, "relay.msg", id, data)
        tx.execute("""INSERT INTO audit(s,item_id,uid,action,time,code)
                   VALUES(?,?,?,'relay.msg',?,'telegram')""", (s, id, peer.uid, now))
        return dict(id=id, n=args["n"], state="queued")
    if op.startswith("job."):
        return politika.job(tx, op, args, peer, cfg)
    if op in ("read", "files", "mark"):
        try:
            ayar.authorize(peer, "approve", cfg)
            owner = True
        except Fault:
            owner = False
        if op != "mark":
            return _page(tx, s, args, op == "files", owner)
        count = 0
        for item in args["items"]:
            count += tx.execute("""UPDATE items SET read_at=? WHERE s=? AND n=?
                AND (? OR type<>'relay.msg') AND (dir='in' OR state='completed')
                AND ?=(SELECT max(n) FROM events WHERE s=items.s AND item_id=items.id)""",
                (now, s, item["n"], owner, item["version"]))
        return {"marked": count}
    if op == "tools":
        direction = "in" if args.get("karsi") else "out"
        row = tx.one("SELECT changed FROM catalogs WHERE s=? AND dir=?", (s, direction))
        return dict(politika._catalog(tx, s, direction), connected=ctx.connected,
                    changed=row["changed"] if row else None)
    if op == "purge":
        return _purge(tx, ctx, args, peer)
    if op in ("threads", "trace", "decisions"):
        owner = ipc.is_owner(peer, cfg)
        if op == "threads":
            return gorunum.threads(tx, s, args, owner)
        if op == "trace":
            return gorunum.trace(tx, s, args, owner)
        return gorunum.decisions(tx, s, args)
    if op == "agenda":
        return gorunum.agenda(tx, s, args.get("kisa", False))
    if op == "export":
        return gorunum.export_page(tx, ctx, args)
    if op == "permissions":
        return gorunum.permissions(tx, ctx, ipc.is_owner(peer, cfg))
    if op == "decision.set":
        return gorunum.set_decision(tx, s, args, peer.uid, now)
    if op == "auto.unhalt":
        return {"cleared": politika.unhalt(tx, s, peer.uid, now)}
    if op == "purge.preview":
        return {"rows": gorunum.purge_rows(tx, s, args, now), "untouched": gorunum.untouched(tx, s)}
    row = _item(tx, s, args["id"])
    id = row["id"]
    if op == "auto.resume":
        _thread(tx, s, id)
        tx.execute("UPDATE items SET auto_turns=0 WHERE s=? AND id=?", (s, id))
        tx.execute("INSERT INTO audit(s,item_id,uid,action,time,code) VALUES(?,?,?,'resume',?,'approved')",
                   (s, id, peer.uid, now))
        event(tx, ctx, "delivery", id)
        return dict(n=row["n"], id=id, auto_turns=0)
    if op == "fetch":
        file = tx.one("SELECT id,size,sha256 FROM files WHERE s=? AND id=? AND state='complete'",
                      (s, id))
        if not file or row["dir"] != "in":
            raise Fault("conflict")
        return file
    if row["dir"] == "in":
        ayar.authorize(peer, "approve", cfg)
    if op == "preview":
        view = politika.preview(tx, id, cfg)
        if "neden" in view:
            try:
                ayar.authorize(peer, "approve", cfg)
            except Fault:
                del view["neden"]
        return view
    if op == "approve":
        return politika.approve(tx, id, args["ozet"], peer, cfg)
    if op == "cancel":
        return _cancel(tx, ctx, peer, row)
    raise Fault("schema")


async def dispatch(ctx: Context, peer: Peer, op: str, args: Obj) -> Obj:
    cfg = ctx.cfg
    ayar.authorize(peer, op, cfg)
    error = ctx.fault
    if error and op not in ("status", "config", "validate"):
        raise Fault("config", error.field)
    if op in ("config", "validate", "admin.rev"):
        if error:
            if op == "config":
                return dict(valid=False, error=dict(code=error.code, field=error.field))
            raise Fault("config", error.field)
        if op == "validate" and ayar.service_config(ctx.root) != cfg:
            raise Fault("conflict")
        if op == "config":
            return dict(rev=cfg.rev, valid=True, raw=cfg.raw, es_chat_id=ayar.has_peer_chat(cfg))
        return dict(rev=cfg.rev, valid=True)
    if op == "public":
        return kripto.public(ctx.me)
    if op in ("status", "auto.status"):
        auto = ctx.store.write(lambda tx: _auto_status(tx, ctx)) if not error else None
        if op == "auto.status":
            return auto
        status = ctx.store.query("status", {})
        disk = await asyncio.to_thread(dosya.usage, ctx.root)
        disk["free"] = shutil.disk_usage(ctx.root / "var/lib/kovan").free
        failed = ctx.store.write(lambda tx: tx.one(
            "SELECT count(*) AS n FROM notices WHERE state='failed'", ()))
        status.update(mode=ctx.mode, local_kid=ctx.me.kid, connected=ctx.connected,
                      telegram_failed=failed["n"],
                      disk=disk, otomatik=auto,
                      error=dict(code=error.code, field=error.field) if error else None)
        return status
    if ctx.delivery is None or ctx.stop.is_set():
        raise Fault("closed")

    def perform(tx):
        result = _operation(tx, ctx, peer, op, args)
        ayar.authorize(peer, op, cfg)
        return result

    with politika.bind(ctx):
        data = ctx.store.write(perform)
    if op == "purge":
        freed = 0
        for row in data:
            freed += await asyncio.to_thread(dosya.copy_size, ctx.root, row)
            await asyncio.to_thread(dosya.purge_copy, ctx.root, row)
        return {"purged": len(data), "bayt": freed}
    if op == "purge.preview":
        items = []
        for row in data["rows"]:
            disk = await asyncio.to_thread(dosya.copy_size, ctx.root, row)
            items.append(dict(row, disk=disk))
        return {"items": items, "toplam_bayt": sum(item["disk"] for item in items),
                "dokunulmayan_devam_eden": data["untouched"],
                "not": "Önizleme hiçbir şeyi silmez. Devam eden veya kısmi aktarımlar aday olmaz."}
    if op in ("approve", "cancel", "job.finish", "telegram.reply") or args.get("otomatik"):
        ctx.wake.set()
    return data
