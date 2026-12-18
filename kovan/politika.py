"""Onay, otomatik harcama ve iş kararları. Yazma işlemini çağıran açar."""

import hashlib
import secrets
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timezone
from weakref import WeakKeyDictionary

from . import araclar, ayar
from .cerceve import MAX_FRAME
from .telegram import short_code
from .kripto import stream_id
from .protokol import b64, canonical, decode, validate_data
from .sozlesme import Clock, Config, Context, Fault, Id, Ms, Obj, Peer, Tx

_ctx = ContextVar("kovan_policy", default=None)
_clocks = WeakKeyDictionary()
KINDS = {"send_msg": "msg", "send_call": "tool.call", "send_file": "file.offer",
         "run_call": "tool.call"}
PERMISSIONS = {"send_msg": "mesaj", "send_call": "arac_cagir",
               "send_file": "dosya", "run_call": "arac_sun"}


@contextmanager
def bind(ctx: Context):
    """IPC dışındaki işlerde de aynı saat ve Delivery örneğini kullan."""
    token = _ctx.set(ctx)
    try:
        yield
    finally:
        _ctx.reset(token)


def _now():
    ctx = _ctx.get()
    return (ctx.clock if ctx else Clock()).wall_ms()


def current() -> Context:
    ctx = _ctx.get()
    if ctx is None:
        raise Fault("internal")
    return ctx


def _check(ok, code="conflict"):
    if not ok:
        raise Fault(code)


def _active(tx):
    row = tx.one("SELECT * FROM streams WHERE state='active'", ())
    _check(row)
    return row["s"]


def _event(tx, s, kind, id, now, cfg, n=None, day=None):
    tx.execute("INSERT INTO events(s,kind,item_id,created) VALUES(?,?,?,?)", (s, kind, id, now))
    if (n or day) and cfg.raw["telegram"]["acik"]:
        tx.execute("""INSERT OR IGNORE INTO notices(key,kind,item_n,day,state,tries,retry_at)
                   VALUES(?,?,?,?,'pending',0,?)""", (kind + ":" + (day or id), kind, n, day, now))


def check_clock(clock: Clock, reset=False):
    """Başlangıçta ve saat doğrulamasından sonraki HUP'ta reset=True."""
    diff = clock.wall_ms() - 1000 * clock.monotonic()
    previous = _clocks.get(clock, diff)
    if not reset and (previous is None or abs(previous - diff) > 300000):
        _clocks[clock] = None
        raise Fault("policy", "clock")
    _clocks[clock] = diff


def budget(tx, cfg, now):
    """Ayar değişiminde de çağrılır. Uyarı ve skipped kararı aynı Tx'tedir."""
    if _ctx.get():
        check_clock(_ctx.get().clock)
    day = datetime.fromtimestamp(now // 1000, timezone.utc).date().isoformat()
    meta = {row["key"]: row["value"] for row in tx.all(
        "SELECT key,value FROM meta WHERE key IN ('last_utc_day','last_wall_ms')", ())}
    if day < meta.get("last_utc_day", day) or now < int(meta.get("last_wall_ms", 0)):
        raise Fault("policy", "clock")
    for key, value in (("last_utc_day", day), ("last_wall_ms", str(now))):
        tx.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, value))
    tx.execute("INSERT OR IGNORE INTO auto_days(day,used,warned) VALUES(?,0,0)", (day,))
    used = tx.one("SELECT used FROM auto_days WHERE day=?", (day,))["used"]
    limit = cfg.raw["otomatik"]["gunluk_sinir"]
    if used >= limit:
        if tx.execute("UPDATE auto_days SET warned=1 WHERE day=? AND warned=0", (day,)):
            _event(tx, _active(tx), "limit", None, now, cfg, day=day)
        tx.execute("""UPDATE auto_jobs SET state='skipped',reason='limit'
                      WHERE state='pending' AND kind='auto'""", ())
    return {"day": day, "used": used, "limit": limit}


def _catalog(tx, s, direction):
    row = tx.one("SELECT rev,tools FROM catalogs WHERE s=? AND dir=?", (s, direction))
    if not row:
        return {"rev": None, "tools": []}
    # tools sütunu C(dizi), decode üst düzeyde nesne bekler.
    return dict(rev=row["rev"], **decode(b'{"tools":' + row["tools"] + b'}', 262144 + 32))


def _tool(cat, data):
    _check(cat["rev"] == data["rev"], "stale_catalog")
    tool = next((t for t in cat["tools"] if t["name"] == data["name"]), None)
    _check(tool, "stale_catalog")
    araclar.validate_args(tool["schema"], data["args"])
    return tool


GATES = ("olcum", "bitis", "kapsam", "konu_token")
REASONS = ("tur", "butce", "sure", "olcum")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
              "cache_read_input_tokens")


def expired(cfg: Config, now: Ms) -> bool:
    bitis = cfg.raw["otomatik"].get("bitis")
    return bitis is not None and now >= ayar.expiry_ms(bitis)


def bounded(cfg: Config, thread) -> bool:
    auto = cfg.raw["otomatik"]
    return auto.get("kapsam", "hepsi") == "konular" and thread in auto["konular"]


def halted(tx, s) -> bool:
    return tx.one("SELECT 1 FROM auto_halts WHERE s=? AND cleared IS NULL", (s,)) is not None


def thread_used(tx, s, thread) -> int:
    row = tx.one("SELECT used FROM thread_tokens WHERE s=? AND thread=?", (s, thread))
    return row["used"] if row else 0


def gate(tx: Tx, cfg: Config, s, thread, now: Ms) -> None:
    """Her otomatik kararın ortak kapısı: ölçüm durması, süre, kapsam ve konu bütçesi.

    Sahip onayı ve Telegram talimatı bu kapıdan geçmez. Günlük ve tur sınırı ayrıca uygulanır.
    """
    auto = cfg.raw["otomatik"]
    if halted(tx, s):
        raise Fault("policy", "olcum")
    if expired(cfg, now):
        raise Fault("policy", "bitis")
    if auto.get("kapsam", "hepsi") == "konular" and thread not in auto["konular"]:
        raise Fault("policy", "kapsam")
    limit = auto.get("konu_token_butcesi", 0)
    if limit and thread and thread_used(tx, s, thread) >= limit:
        raise Fault("policy", "konu_token")


def open_count(tx, s, thread) -> int:
    """Konudaki açık madde: onay bekleyen taslaklar ve durumu açık KARAR mesajları."""
    return tx.one("""SELECT
        (SELECT count(*) FROM items WHERE s=? AND thread=? AND state IN ('draft','pending_owner'))
        + (SELECT count(*) FROM messages m LEFT JOIN decisions d ON d.s=m.s AND d.id=m.id
           WHERE m.s=? AND m.thread=? AND substr(m.text,1,6)='KARAR:'
           AND coalesce(d.state,'open')='open') AS n""", (s, thread, s, thread))["n"]


def thread_done(tx: Tx, cfg: Config, s, thread, reason: str, marker: str, now: Ms) -> bool:
    """İçeriksiz kapanış: yalnız konu kodu, neden ve açık madde sayısı. Olay başına bir kez."""
    _check(reason in REASONS, "internal")
    code = f"{reason}:{marker}"
    if tx.one("""SELECT 1 FROM audit WHERE s=? AND item_id=? AND action='thread_done'
                 AND code=?""", (s, thread, code)):
        return False
    tx.execute("""INSERT INTO audit(s,item_id,uid,action,time,code)
                  VALUES(?,?,NULL,'thread_done',?,?)""", (s, thread, now, code))
    _event(tx, s, "limit", thread, now, cfg)
    root = tx.one("SELECT n FROM items WHERE s=? AND id=?", (s, thread))
    if root and cfg.raw["telegram"]["acik"]:
        tx.execute("""INSERT OR IGNORE INTO notices(key,kind,item_n,state,tries,retry_at,
                      reason,open_count) VALUES(?,'thread_done',?,'pending',0,?,?,?)""",
                   (f"thread_done:{thread}:{code}", root["n"], now, reason,
                    open_count(tx, s, thread)))
    return True


def _skip_thread(tx, s, thread, reason):
    tx.execute("""UPDATE auto_jobs SET state='skipped',reason=?
               WHERE s=? AND state='pending' AND kind='auto' AND trigger_id IN
               (SELECT id FROM items WHERE s=? AND thread=?)""", (reason, s, s, thread))


# Tek iş için yerel üst sınır. Bütçe ayarından bağımsızdır.
MAX_JOB_TOKENS = 10_000_000


def tokens(usage) -> int | None:
    """Claude sonuç JSON'undaki kullanım. Eksik veya bozuksa None, yani ölçüm yok."""
    if (type(usage) is not dict
            or not {"input_tokens", "output_tokens"} <= usage.keys() <= set(USAGE_KEYS)
            or any(type(v) is not int or not 0 <= v <= MAX_JOB_TOKENS for v in usage.values())):
        return None
    total = sum(usage.values())
    return total if 0 < total <= MAX_JOB_TOKENS else None


def _halt(tx, cfg, s, job_id, thread, now):
    """Ölçüm alınamadı: sahip temizleyene kadar tüm otomatik kararlar durur."""
    if not tx.execute("""INSERT OR IGNORE INTO auto_halts(s,job_id,reason,created)
                         VALUES(?,?,'olcum',?)""", (s, job_id, now)):
        return
    tx.execute("""UPDATE auto_jobs SET state='skipped',reason='olcum'
                  WHERE s=? AND state='pending' AND kind='auto'""", (s,))
    if cfg is not None and cfg.raw and thread:
        thread_done(tx, cfg, s, thread, "olcum", job_id, now)


def meter(tx: Tx, cfg: Config, s, row: Obj, usage, now: Ms) -> int | None:
    """(akış, konu) başına kalıcı yerel token sayacı. Bütçe yalnız otomatik işlerden düşer."""
    thread = _message(tx, s, row["trigger_id"])["thread"]
    count = tokens(usage)
    auto = row["kind"] == "auto"
    tx.execute("""INSERT OR IGNORE INTO thread_tokens(s,thread,used,owner_used,jobs,warned,updated)
                  VALUES(?,?,0,0,0,0,?)""", (s, thread, now))
    before = thread_used(tx, s, thread)
    tx.execute("""UPDATE thread_tokens SET used=used+?,owner_used=owner_used+?,jobs=jobs+1,
                  updated=? WHERE s=? AND thread=?""",
               ((count or 0) if auto else 0, 0 if auto else (count or 0), now, s, thread))
    if count is None:
        if auto:
            _halt(tx, cfg, s, row["job_id"], thread, now)
        return None
    limit = cfg.raw["otomatik"].get("konu_token_butcesi", 0)
    if not auto or not limit:
        return count
    after = before + count
    if after * 5 >= limit * 4 and tx.execute(
            "UPDATE thread_tokens SET warned=1 WHERE s=? AND thread=? AND warned=0", (s, thread)):
        _event(tx, s, "limit", thread, now, cfg)
        root = tx.one("SELECT n FROM items WHERE s=? AND id=?", (s, thread))
        if root and cfg.raw["telegram"]["acik"]:
            tx.execute("""INSERT OR IGNORE INTO notices(key,kind,item_n,state,tries,retry_at)
                          VALUES(?,'thread_budget',?,'pending',0,?)""",
                       (f"thread_budget:{s}:{thread}", root["n"], now))
    if before < limit <= after:
        _skip_thread(tx, s, thread, "konu_token")
        thread_done(tx, cfg, s, thread, "butce", row["job_id"], now)
    return count


def unhalt(tx: Tx, s, uid: int, now: Ms) -> int:
    count = tx.execute("""UPDATE auto_halts SET cleared=?,cleared_by=?
                          WHERE s=? AND cleared IS NULL""", (now, uid, s))
    if count:
        tx.execute("""INSERT INTO audit(s,item_id,uid,action,time,code)
                      VALUES(?,NULL,?,'unhalt',?,'approved')""", (s, uid, now))
    return count


def housekeeping(tx: Tx, cfg: Config, now: Ms) -> None:
    """Süre dolunca bekleyen otomatik işleri atla ve sınırlı konulara kapanış bildir."""
    if not cfg.raw or not expired(cfg, now):
        return
    row = tx.one("SELECT s FROM streams WHERE state='active'", ())
    if not row:
        return
    s, auto = row["s"], cfg.raw["otomatik"]
    tx.execute("""UPDATE auto_jobs SET state='skipped',reason='bitis'
                  WHERE s=? AND state='pending' AND kind='auto'""", (s,))
    if auto["acik"] and auto.get("kapsam", "hepsi") == "konular":
        for thread in auto["konular"]:
            if tx.one("SELECT 1 FROM threads WHERE s=? AND id=?", (s, thread)):
                thread_done(tx, cfg, s, thread, "sure", auto["bitis"], now)


def debit(tx: Tx, id: Id, kind: str, cfg: Config, now: Ms) -> None:
    action = {"msg": "send_msg", "tool.call": "send_call", "file.offer": "send_file",
              "tool.result": "run_call"}.get(kind, kind)
    auto = cfg.raw["otomatik"]
    perms = auto["izinler"]
    _check(auto["acik"] and action in PERMISSIONS and perms[PERMISSIONS[action]], "policy")
    s = _active(tx)
    item = tx.one("SELECT thread FROM items WHERE s=? AND id=?", (s, id))
    gate(tx, cfg, s, item["thread"] if item else None, now)
    if action == "send_file":
        row = tx.one("SELECT kind FROM files WHERE s=? AND id=?", (_active(tx), id))
        _check(row and (row["kind"] == "file" or perms["kod"]), "policy")
    if action == "run_call":
        s = _active(tx)
        call = tx.one("SELECT name,rev,args FROM calls WHERE s=? AND id=?", (s, id))
        _check(call, "policy")
        call["args"] = decode(call["args"], 16384)
        _check(_tool(_catalog(tx, s, "out"), call)["otomatik_izinli"], "policy")
    _check(not tx.one("SELECT 1 FROM auto_debits WHERE action_id=?", (id,)))
    state = budget(tx, cfg, now)
    if state["used"] >= state["limit"]:
        raise Fault("policy", "limit")
    tx.execute("INSERT INTO auto_debits(action_id,day,kind,created) VALUES(?,?,?,?)",
               (id, state["day"], action, now))
    tx.execute("UPDATE auto_days SET used=used+1 WHERE day=?", (state["day"],))
    if state["used"] + 1 == state["limit"]:
        budget(tx, cfg, now)


def digest(intent: Obj) -> str:
    return hashlib.sha256(b"kovan/v1/approval\0" + canonical(intent)).hexdigest()


def freeze(tx, s, id, action, data, author, cfg):
    intent = dict(v=1, stream=s, id=id, action=action, data=data, policy_rev=cfg.rev)
    tx.execute("""INSERT INTO drafts(s,id,intent,digest,author,policy_rev)
               VALUES(?,?,?,?,?,?)""", (s, id, canonical(intent), digest(intent), author, cfg.rev))
    return digest(intent)


def _load(tx, id, cfg):
    row = tx.one("""SELECT d.*,i.n,i.state,i.type,i.dir,i.thread,t.peer_kid,t.local_kid,t.mode
                  FROM drafts d JOIN streams t USING(s) JOIN items i USING(s,id)
                  WHERE t.state='active' AND d.id=?""", (id,))
    _check(row, "unknown_ref")
    intent = decode(row["intent"], 524288)
    _check(intent.keys() == {"v", "stream", "id", "action", "data", "policy_rev"}
           and type(intent["v"]) is int and intent["v"] == 1
           and intent["stream"] == row["s"] and intent["id"] == id
           and intent["policy_rev"] == row["policy_rev"] and digest(intent) == row["digest"])
    peer = ayar.remote(cfg.raw["es"])
    pair = row["local_kid"], row["peer_kid"]
    _check(peer and peer.kid == pair[1] and row["s"] == stream_id(
        *(pair if row["mode"] == "server" else pair[::-1])))
    action = intent["action"]
    _check(KINDS.get(action) == row["type"] and (row["dir"] == "in") == (action == "run_call"))
    if row["approved"] is None:
        _check(row["state"] == ("pending_owner" if action == "run_call" else "draft"))
        data = intent["data"]
        _check(row["thread"] == data["thread"])
        if row["type"] == "tool.call":
            saved = tx.one("SELECT name,rev,args,state FROM calls WHERE s=? AND id=?",
                           (row["s"], id))
            _check(saved and saved["state"] == row["state"]
                   and saved["name"] == data["name"] and saved["rev"] == data["rev"]
                   and saved["args"] == canonical(data["args"]))
        if action == "run_call":
            ctx = _ctx.get()
            _check(ctx, "internal")
            cat = araclar.catalog(ctx.root / "etc/kovan/araclar.json")
            call = {k: data[k] for k in ("name", "rev", "args", "thread")}
            validate_data("tool.call", call)
            _check(data == dict(call, **asdict(araclar.plan(cat, call))), "stale_catalog")
        else:
            validate_data(row["type"], data)
        if action == "send_call":
            _tool(_catalog(tx, row["s"], "in"), data)
        if action == "send_file":
            file = tx.one("""SELECT name,mime,kind,size,chunk,sha256 FROM files
                          WHERE s=? AND id=? AND state='staged'""", (row["s"], id))
            _check(file and data == dict(file, thread=row["thread"]))
            _check(data["size"] <= cfg.raw["dosya"]["azami_mib"] << 20, "too_large")
    return row, intent


def _view(row, intent):
    return dict(id=row["id"], n=row["n"], state=row["state"], peer_kid=row["peer_kid"],
                intent=intent, ozet=digest(intent))


def preview(tx: Tx, id: Id, cfg: Config) -> Obj:
    row, intent = _load(tx, id, cfg)
    if row["approved"] is None and row["policy_rev"] != cfg.rev:
        intent["policy_rev"] = cfg.rev
        tx.execute("UPDATE drafts SET intent=?,digest=?,policy_rev=? WHERE s=? AND id=?",
                   (canonical(intent), digest(intent), cfg.rev, row["s"], id))
    view = _view(row, intent)
    job = tx.one("""SELECT reason FROM auto_jobs WHERE s=? AND action_id=?
                    AND state='done' AND reason IS NOT NULL""", (row["s"], id))
    if job:
        view["neden"] = job["reason"]
    return view


def check_turn(tx, s, thread, cfg):
    limit = cfg.raw["otomatik"].get("konu_tur_siniri", 0)
    if limit and thread and tx.one(
            "SELECT 1 FROM items WHERE s=? AND id=? AND auto_turns>=?", (s, thread, limit)):
        raise Fault("policy", "konu_tur_siniri")


def _turn(tx, row, mode, cfg, now):
    """auto sayacı artırır, sahip onayı sıfırlar. Telegram talimatı sayaca dokunmaz."""
    s, thread = row["s"], row["thread"]
    if mode == "talimat":
        return
    tx.execute("""UPDATE items SET auto_turns=CASE WHEN ? THEN auto_turns+1 ELSE 0 END
                  WHERE s=? AND id=?""", (mode == "auto", s, thread))
    limit = cfg.raw["otomatik"].get("konu_tur_siniri", 0)
    if not limit or not tx.one("SELECT 1 FROM items WHERE s=? AND id=? AND auto_turns=?",
                               (s, thread, limit)):
        return
    _skip_thread(tx, s, thread, "thread_limit")
    if bounded(cfg, thread):
        thread_done(tx, cfg, s, thread, "tur", row["id"], now)
        return
    _event(tx, s, "limit", thread, now, cfg)
    if cfg.raw["telegram"]["acik"]:
        tx.execute("""INSERT INTO notices(key,kind,item_n,state,tries,retry_at)
                   VALUES(?,'thread_limit',?,'pending',0,?)""",
                   ("thread_limit:" + row["id"], row["n"], now))


def _approve(tx, id, expected, peer, cfg, automatic, *, owner_uid=None):
    ctx = _ctx.get()
    row, intent = _load(tx, id, cfg)
    _check(row["digest"] == expected)
    if row["approved"] is not None:
        return _view(row, intent)
    _check(row["policy_rev"] == cfg.rev and ctx and ctx.cfg.rev == cfg.rev)
    now = _now()
    action, s = intent["action"], row["s"]
    uid = peer.uid
    source = "auto" if automatic else "approved"
    if owner_uid is not None:
        _check(not automatic and action == "send_msg"
               and owner_uid == ayar._roles(cfg.raw)["sahip"], "policy")
        uid, source = owner_uid, "telegram-talimat"
    if automatic:
        _check(action != "run_call" and peer.uid == row["author"], "policy")
        # Doğrudan --otomatik da koşucu önerisi de aynı kapsamla yeniden denetlenir.
        gate(tx, cfg, s, row["thread"], now)
        check_turn(tx, s, row["thread"], cfg)
        debit(tx, id, action, cfg, now)
    if action == "run_call":
        _check(tx.execute("""UPDATE calls SET state='ready',decision_uid=?
               WHERE s=? AND id=? AND state='pending_owner'""", (peer.uid, s, id)) == 1)
        state = "ready"
    else:
        ctx.delivery.enqueue(tx, row["type"], id, intent["data"])
        if action == "send_msg":
            mode = "auto" if automatic else "human" if owner_uid is None else "talimat"
            _turn(tx, row, mode, cfg, now)
        state = "queued"
        if action == "send_call":
            tx.execute("UPDATE calls SET state='queued' WHERE s=? AND id=?", (s, id))
    if not automatic and owner_uid is None:
        ayar.authorize(peer, "approve", cfg)
    _check(ctx.cfg.rev == cfg.rev)
    _check(tx.execute("""UPDATE drafts SET approver=?,approved=?
           WHERE s=? AND id=? AND approved IS NULL""", (uid, now, s, id)) == 1)
    tx.execute("UPDATE items SET state=? WHERE s=? AND id=?", (state, s, id))
    tx.execute("INSERT INTO audit(s,item_id,uid,action,digest,time,code) VALUES(?,?,?,?,?,?,?)",
               (s, id, uid, action, expected, now, source))
    _event(tx, s, "delivery", id, now, cfg)
    row["state"] = state
    return _view(row, intent)


def approve(tx: Tx, id: Id, digest: str, peer: Peer, cfg: Config) -> Obj:
    ayar.authorize(peer, "approve", cfg)
    return _approve(tx, id, digest, peer, cfg, False)


def telegram_reply(tx, parent, text, peer):
    """Sahip isteğini aynı mesajın diğer işlerinden bağımsız kaydet."""
    ctx = current()
    s, cfg = ctx.delivery.s, ctx.cfg
    if peer is None:
        _check(ctx.mode == "client" and cfg.raw["telegram"]["es_aktarim"], "policy")
        owner = ayar._roles(cfg.raw)["sahip"]
    else:
        ayar.authorize(peer, "telegram.reply", cfg)
        owner = peer.uid
    job_id, now = str(uuid.uuid4()), _now()
    data = dict(reply_to=parent, text=text)
    validate_data("relay.msg", data)
    ctx.delivery.check_references(tx, "relay.msg", job_id, data)
    _check(_message(tx, s, parent), "unknown_ref")
    tx.execute("""INSERT INTO auto_jobs(s,job_id,trigger_id,kind,source,instruction,owner_uid,
                  state,policy_rev,created) VALUES(?,?,?,'talimat','telegram',?,?,'pending',?,?)""",
               (s, job_id, parent, text, owner, cfg.rev, now))
    # Talimat tur sayacını sıfırlamaz, süreyi yenilemez. Devam yalnız `kovan oto devam`.
    _event(tx, s, "job", parent, now, cfg)
    return dict(job_id=job_id, kod=short_code(parent))


def automatic(tx, id, peer, cfg):
    row, _ = _load(tx, id, cfg)
    op = {"msg": "draft.msg", "tool.call": "draft.call", "file.offer": "draft.file"}[row["type"]]
    ayar.authorize_auto(peer, op, cfg)
    result = _approve(tx, id, row["digest"], peer, cfg, True)
    ayar.authorize_auto(peer, op, cfg)
    return result


def _enabled(cfg, now=None):
    auto = cfg.raw["otomatik"]
    return (auto["acik"] and not expired(cfg, _now() if now is None else now)
            and any(auto["izinler"][k] for k in ("mesaj", "arac_cagir", "dosya")))


def schedule(tx, body, cfg, now):
    """Yalnız ilk gelen kabulün işleminde çağrılır."""
    if body["type"] != "msg" or not _enabled(cfg, now):
        return
    s, id = body["stream"], body["id"]
    try:
        check_turn(tx, s, body["data"]["thread"], cfg)
        gate(tx, cfg, s, body["data"]["thread"], now)
        state = budget(tx, cfg, now)
    except Fault as exc:
        if exc.field in ("clock", "konu_tur_siniri", *GATES):
            return
        raise
    if state["used"] < state["limit"] and tx.execute("""
        INSERT OR IGNORE INTO auto_jobs(s,job_id,trigger_id,kind,state,policy_rev,created)
        SELECT s,id,id,'auto','pending',?,? FROM items
        WHERE s=? AND id=? AND type='msg' AND dir='in' AND state='accepted'""",
        (cfg.rev, now, s, id)):
        _event(tx, s, "job", id, now, cfg)


def expire_jobs(tx, now, restart=False, cfg=None):
    """Süresi dolan veya yeniden başlatmada yarım kalan iş. Otomatik işte ölçüm yoktur."""
    rows = tx.all("""SELECT s,job_id,trigger_id,kind FROM auto_jobs
                     WHERE state='running' AND (? OR started<=?)""", (restart, now - 630000))
    tx.execute("""UPDATE auto_jobs SET state='failed',reason='timeout'
               WHERE state='running' AND (? OR started<=?)""", (restart, now - 630000))
    for row in rows:
        if row["kind"] == "auto":
            msg = _message(tx, row["s"], row["trigger_id"])
            _halt(tx, cfg, row["s"], row["job_id"], msg and msg["thread"], now)


def _message(tx, s, id):
    return tx.one("""SELECT subject,thread,text,reply_to FROM messages m JOIN threads t
                  ON t.s=m.s AND t.id=m.thread WHERE m.s=? AND m.id=?""", (s, id))


def _history(tx, s, job):
    rows = tx.all("""SELECT i.id,i.dir,m.reply_to,m.text FROM items i JOIN messages m USING(s,id)
                     WHERE i.s=? AND i.thread=? AND i.id<>? AND i.state IN ('accepted','sent','acked')
                     ORDER BY i.n DESC LIMIT 10""",
                  (s, job["message"]["thread"], job["trigger_id"]))
    # Kontrol karakterleri JSON'da büyüyebilir. RPC zarfına da yer bırak.
    remaining = MAX_FRAME - 1024 - len(canonical(job))
    history = []
    for row in rows:
        remaining -= len(canonical(row)) + 1
        if remaining < 0:
            break
        history.append(row)
    return history[::-1]


def _take(tx, s, peer, cfg, now):
    housekeeping(tx, cfg, now)
    tx.execute("""UPDATE auto_jobs SET state='skipped',reason='policy'
               WHERE state='pending' AND (s<>? OR policy_rev<>? OR (kind='auto' AND ?))""",
               (s, cfg.rev, not _enabled(cfg, now)))
    if tx.one("SELECT 1 FROM auto_jobs WHERE state='running'", ()):
        return {}
    pending = """SELECT * FROM auto_jobs WHERE s=? AND state='pending'
                 ORDER BY created,rowid LIMIT 1"""
    while True:
        row = tx.one(pending, (s,))
        if not row or row["kind"] != "auto":
            break
        try:
            # Kapsam, süre, ölçüm ve konu bütçesi iş başlamadan yeniden denetlenir.
            gate(tx, cfg, s, _message(tx, s, row["trigger_id"])["thread"], now)
        except Fault as exc:
            tx.execute("""UPDATE auto_jobs SET state='skipped',reason=?
                          WHERE s=? AND job_id=? AND state='pending'""", (exc.field, s, row["job_id"]))
            continue
        state = budget(tx, cfg, now)
        if state["used"] >= state["limit"]:
            row = tx.one(pending, (s,))
        break
    if not row:
        return {}
    id, lease = row["trigger_id"], b64(secrets.token_bytes(32))
    auto = cfg.raw["otomatik"]
    job = dict(trigger_id=id, lease=lease, policy_rev=cfg.rev, model=auto["model"],
               kasa=auto["kasa"], kasa_haric=auto.get("kasa_haric", []),
               message=_message(tx, s, id))
    rev = None
    if row["kind"] == "talimat":
        job.update(kind="talimat", job_id=row["job_id"], instruction=row["instruction"],
                   tools=[], permissions={k: k == "mesaj" for k in auto["izinler"]})
        job["history"] = _history(tx, s, job)
    else:
        cat = _catalog(tx, s, "in")
        rev = cat["rev"]
        job.update(permissions=auto["izinler"], tools=cat["tools"])
    _check(tx.execute("""UPDATE auto_jobs SET state='running',lease=?,uid=?,started=?,catalog_rev=?
        WHERE s=? AND job_id=? AND state='pending'""", (lease, peer.uid, now, rev, s, row["job_id"])))
    return job


def _propose(tx, row, action, cfg, peer, now):
    kind = action["type"]
    if kind == "none":
        return None
    s, trigger = row["s"], row["trigger_id"]
    msg = _message(tx, s, trigger)
    thread = msg["thread"]
    if row["kind"] == "talimat":
        _check(kind in ("msg", "sor"), "policy")
        if kind == "msg":
            _check(action["text"].strip() != row["instruction"].strip(), "policy")
    else:
        # Öneri anında kapsam yeniden denetlenir. Onay (_approve) aynı kapıdan tekrar geçer.
        gate(tx, cfg, s, thread, now)
        check_turn(tx, s, thread, cfg)
    id = str(uuid.uuid4())
    if kind == "tool.call":
        data = dict(thread=thread, rev=row["catalog_rev"], name=action["name"], args=action["args"])
        _tool(_catalog(tx, s, "in"), data)
        intent = "send_call"
    else:
        data = dict(thread=thread, subject=msg["subject"], reply_to=trigger, text=action["text"])
        intent = "send_msg"
    validate_data(KINDS[intent], data)
    tx.execute("""INSERT INTO items(s,id,dir,type,state,thread,created,origin)
               VALUES(?,?,'out',?,'draft',?,?,'auto')""", (s, id, KINDS[intent], thread, now))
    if kind == "tool.call":
        tx.execute("""INSERT INTO calls(s,id,name,rev,args,state) VALUES(?,?,?,?,?,'draft')""",
                   (s, id, data["name"], data["rev"], canonical(data["args"])))
    owner = row["owner_uid"]
    expected = freeze(tx, s, id, intent, data, peer.uid if owner is None else owner, cfg)
    if kind == "sor":
        n = tx.one("SELECT n FROM items WHERE s=? AND id=?", (s, id))["n"]
        _event(tx, s, "approval", id, now, cfg, n=n)
    else:
        _approve(tx, id, expected, peer, cfg, owner is None, owner_uid=owner)
    return id


def job(tx, op, args, peer, cfg):
    """dispatch için job.take/finish/fail. Girdi IPC'de kapalı şemayla denetlenir."""
    from .oto import FAIL_CODES, validate_action
    ayar.authorize(peer, op, cfg)
    s, now = _active(tx), _now()
    if op == "job.take":
        expire_jobs(tx, now, cfg=cfg)
        return _take(tx, s, peer, cfg, now)
    _check(op in ("job.fail", "job.finish"), "schema")
    id = args["trigger_id"]
    row = tx.one("SELECT * FROM auto_jobs WHERE s=? AND trigger_id=? AND lease=?",
                 (s, id, args["lease"]))
    _check(row and row["uid"] == peer.uid, "policy")
    if row["state"] == "done" or row["state"] == "failed" and op == "job.fail":
        return {"state": row["state"], "action_id": row["action_id"]}
    _check(row["state"] == "running" and 0 <= now - row["started"] < 630000)
    _check(_ctx.get() and _ctx.get().cfg.rev == cfg.rev, "policy")
    reason = action_id = None
    if op == "job.fail":
        _check(args["code"] in FAIL_CODES, "schema")
        state, reason = "failed", args["code"]
        # Kiralanan otomatik işte eksik ölçüm de durma nedenidir.
        if row["kind"] == "auto" or "usage" in args:
            meter(tx, cfg, s, row, args.get("usage"), now)
    else:
        _check(row["reason"] != "policy", "policy")
        _check(row["kind"] == "talimat" or _enabled(cfg, now), "policy")
        _check(cfg.rev == row["policy_rev"] == args["policy_rev"], "policy")
        validate_action(args["action"])
        if row["kind"] == "auto" and tokens(args.get("usage")) is None:
            # Ölçümsüz otomatik sonuç gönderilmez. Durma kaydı aynı işlemde kalıcılaşır.
            meter(tx, cfg, s, row, None, now)
            state, reason = "failed", "olcum"
        else:
            action_id = _propose(tx, row, args["action"], cfg, peer, now)
            meter(tx, cfg, s, row, args.get("usage"), now)
            if args["action"]["type"] == "sor":
                reason = args["action"]["neden"]
            state = "done"
    ayar.authorize(peer, op, cfg)
    _check(tx.execute("""UPDATE auto_jobs SET state=?,action_id=?,reason=?
           WHERE s=? AND job_id=? AND state='running'""",
                      (state, action_id, reason, s, row["job_id"])))
    _event(tx, s, "job", id, now, cfg)
    return {"state": state, "action_id": action_id}
