"""v1.1 yerel görünümleri. Hepsi salt okunurdur ve okundu işareti koymaz.

Yalnız `karar` durumu ve sahip kararlı temizlik yazar. Hiçbiri tel protokolüne,
onay kapısına veya otomatik izinlere dokunmaz, yeni bir gönderim yolu açmaz.
"""

from datetime import datetime, timezone

from . import ayar, kripto, politika
from .protokol import MAX_PLAIN, b64, canonical, decode, unb64
from .sozlesme import Fault, Obj, Record, Remote, Tx

PAGE_BYTES = 1 << 20
DECISION_PREFIX = "KARAR:"
DECISION_NOTE = "Yerel görünüm. KARAR durumu hiçbir işlem yetkisi vermez."
EXPORT_NOTE = ("Bu dışa aktarım imza kanıtı değildir. İmzalar dışa aktarım anında yerel "
               "anahtarlarla yeniden doğrulanmıştır. Kanıt için kovan.db içindeki imzalı "
               "kayıtlar esas alınır.")
# Gelen yanıt bekleyen veya karşıya teslim edilmiş mesajlar. Taslak ve ret sayılmaz.
_DELIVERED = "(x.dir='in' OR x.state IN ('queued','sent','acked'))"


def _thread_id(tx, s, key):
    row = tx.one("SELECT id FROM items WHERE s=? AND (id=? OR n=?)", (s, key, key))
    if not row or not tx.one("SELECT 1 FROM threads WHERE s=? AND id=?", (s, row["id"])):
        raise Fault("unknown_ref")
    return row["id"]


# İlk delivery gönderim kararıdır. Sonraki ACK gündem sırasını değiştirmez.
_LAST = f"""WITH ranked AS (
    SELECT x.n,x.thread,x.dir,min(e.n) AS seq,
           row_number() OVER (PARTITION BY x.thread ORDER BY min(e.n) DESC,x.n DESC) AS pos
    FROM items x JOIN messages y ON y.s=x.s AND y.id=x.id
    LEFT JOIN events e ON e.s=x.s AND e.item_id=x.id
        AND e.kind=CASE x.dir WHEN 'in' THEN 'message' ELSE 'delivery' END
    WHERE x.s=? AND {_DELIVERED}
    GROUP BY x.n
) """


def threads(tx: Tx, s, args: Obj, owner: bool) -> Obj:
    """kovan konu liste: son hareket, okunmamış sayısı ve son yazan."""
    limit = args.get("adet", 20)
    rows = tx.all(_LAST + """
        SELECT i.n,t.id,t.subject AS konu,i.auto_turns AS oto_tur,
          coalesce(k.used,0) AS token,
          (SELECT count(*) FROM items x JOIN messages y ON y.s=x.s AND y.id=x.id
           WHERE x.s=t.s AND x.thread=t.id) AS mesaj,
          max(coalesce((SELECT max(e.created) FROM events e JOIN items x
                        ON x.s=e.s AND x.id=e.item_id
                        WHERE x.s=t.s AND x.thread=t.id AND (? OR x.type<>'relay.msg')), 0),
              (SELECT max(x.created) FROM items x WHERE x.s=t.s AND x.thread=t.id
               AND (? OR x.type<>'relay.msg'))) AS son_hareket,
          (SELECT count(*) FROM items x WHERE x.s=t.s AND x.thread=t.id AND x.read_at IS NULL
           AND (x.dir='in' OR x.state='completed') AND (? OR x.type<>'relay.msg')) AS okunmamis,
          (SELECT CASE x.dir WHEN 'in' THEN 'karsi' ELSE 'biz' END FROM ranked x
           WHERE x.thread=t.id AND x.pos=1) AS son_yazan
        FROM threads t JOIN items i ON i.s=t.s AND i.id=t.id
        LEFT JOIN thread_tokens k ON k.s=t.s AND k.thread=t.id
        WHERE t.s=? AND i.n>? ORDER BY i.n LIMIT ?""",
                  (s, owner, owner, owner, s, args.get("sonra", 0), limit + 1))
    page = rows[:limit]
    return {"items": page, "next": page[-1]["n"] if len(rows) > limit else None}


def agenda(tx: Tx, s, short: bool) -> Obj:
    """Konunun son teslim edilmiş mesajı gelense yanıt bizden, gidense karşıdan beklenir."""
    rows = tx.all(_LAST + """
        SELECT i.n,i.id,i.thread,i.dir,i.created,t.subject AS konu FROM items i
        JOIN threads t ON t.s=i.s AND t.id=i.thread
        JOIN ranked r ON i.n=r.n AND r.pos=1
        ORDER BY r.seq,i.n""", (s,))
    incoming, outgoing = [], []
    for row in rows:
        (incoming if row.pop("dir") == "in" else outgoing).append(row)
    counts = {"bizden_beklenen": len(incoming), "karsidan_beklenen": len(outgoing)}
    if short:
        # Kısa kipte içerik, başlık veya kimlik yok. Yalnız sayılar.
        return counts
    return dict(counts, bizden=incoming[-100:], karsidan=outgoing[-100:])


def _self_key(me) -> Remote:
    pub = kripto.public(me)
    return Remote(me.kid, unb64(pub["ed_public"], 32), unb64(pub["x_public"], 32))


def _signature(row, s, peer, mine, subject):
    """İmzayı ve imzalı gövdenin yerel kayıtla aynılığını yeniden doğrula."""
    incoming = row["dir"] == "in"
    raw, sig = (row["in_body"], row["in_sig"]) if incoming else (row["out_body"], row["out_sig"])
    if raw is None or sig is None:
        return "imza_yok"
    key = peer if incoming else mine
    try:
        body = decode(raw, MAX_PLAIN)
        if key is None or body.get("src") != key.kid:
            return "gecersiz"
        kripto.verify_record(key, Record(body, b64(sig)))
    except (Fault, ValueError, TypeError):
        return "gecersiz"
    data = body.get("data") or {}
    expected = dict(thread=row["thread"], subject=subject, reply_to=row["reply_to"],
                    text=row["text"])
    if (body.get("type") != "msg" or body.get("id") != row["id"] or body.get("stream") != s
            or data != expected):
        return "uyusmazlik"
    return "dogrulandi"


def export_page(tx: Tx, ctx, args: Obj) -> Obj:
    """Sahip talepli dışa aktarım sayfası. Markdown istemcide etkisizleştirilerek yazılır."""
    s = ctx.delivery.s
    thread = _thread_id(tx, s, args["konu"])
    head = tx.one("""SELECT i.n,t.id,t.subject,t.created FROM threads t JOIN items i
                     ON i.s=t.s AND i.id=t.id WHERE t.s=? AND t.id=?""", (s, thread))
    rows = tx.all("""SELECT i.n,i.id,i.dir,i.state,i.created,i.thread,m.reply_to,m.text,
                     ib.body AS in_body,ib.sig AS in_sig,ob.body AS out_body,ob.sig AS out_sig
                     FROM items i JOIN messages m ON m.s=i.s AND m.id=i.id
                     LEFT JOIN inbox ib ON ib.s=i.s AND ib.id=i.id AND ib.outcome='accepted'
                     LEFT JOIN outbox ob ON ob.s=i.s AND ob.id=i.id
                     WHERE i.s=? AND i.thread=? AND i.n>? ORDER BY i.n LIMIT 101""",
                  (s, thread, args.get("sonra", 0)))
    mine = _self_key(ctx.me)
    page, size = [], 4096 + len(canonical(head))
    for row in rows[:100]:
        item = {k: row[k] for k in ("n", "id", "dir", "state", "created", "reply_to", "text")}
        item["imza"] = _signature(row, s, ctx.peer, mine, head["subject"])
        size += len(canonical(item)) + 1
        if page and size > PAGE_BYTES:
            break
        page.append(item)
    more = len(rows) > len(page)
    return {"konu": dict(n=head["n"], id=head["id"], baslik=head["subject"],
                         created=head["created"]),
            "items": page, "next": page[-1]["n"] if more and page else None,
            "not": EXPORT_NOTE}


def _receipt(raw):
    if raw is None:
        return None
    body = decode(raw, MAX_PLAIN)["body"]
    data = body["data"]
    view = dict(tur=body["type"], ts=body["ts"])
    if body["type"] == "nack":
        view["kod"] = data["code"]
    if body["type"] == "file.ack":
        view.update(complete=data["complete"], next=data["next"])
    return view


def _outbox(tx, s, id):
    row = tx.one("""SELECT seq,type,state,tries,last_try,receipt FROM outbox
                    WHERE s=? AND id=?""", (s, id))
    if not row:
        return None, None
    receipt = _receipt(row.pop("receipt"))
    return row, receipt


def trace(tx: Tx, s, args: Obj, owner: bool) -> Obj:
    """kovan teslim: yerel onay, kuyruk, son deneme, ACK veya ret ve araç sonucu."""
    if "kod" in args:
        rows = tx.all("""SELECT * FROM items WHERE s=? AND substr(id,1,6)=?
                         AND (? OR type<>'relay.msg') LIMIT 2""", (s, args["kod"], owner))
        if len(rows) > 1:
            raise Fault("conflict", "kod")
        if not rows:
            raise Fault("not_found", "kod")
        item = rows[0]
    else:
        item = tx.one("SELECT * FROM items WHERE s=? AND (id=? OR n=?)", (s, args["id"], args["id"]))
        if not item or item["type"] == "relay.msg" and not owner:
            raise Fault("unknown_ref")
    id = item["id"]
    view = {k: item[k] for k in ("n", "id", "type", "dir", "state", "created", "thread", "origin")}
    draft = tx.one("SELECT author,approver,approved FROM drafts WHERE s=? AND id=?", (s, id))
    audit = tx.one("""SELECT uid,time,code FROM audit WHERE s=? AND item_id=? AND action IN
                      ('send_msg','send_call','send_file','run_call','relay.msg','purge')
                      ORDER BY n LIMIT 1""", (s, id))
    source = audit["code"] if audit else None
    if source is None and tx.one("SELECT 1 FROM auto_debits WHERE action_id=?", (id,)):
        # Otomatik sunulan gelen çağrı denetim satırı değil, bütçe kaydı bırakır.
        source = "auto"
    view["yerel_onay"] = None if not draft else dict(draft, kaynak=source)
    if item["dir"] == "out":
        queue, receipt = _outbox(tx, s, id)
        view["kuyruk"] = queue and {k: queue[k] for k in ("seq", "state", "tries")}
        view["son_deneme"] = queue and queue["last_try"]
        view["makbuz"] = receipt
        if item["type"] == "file.offer":
            steps = tx.all("""SELECT type,state,tries,last_try,receipt FROM outbox
                              WHERE s=? AND parent=? ORDER BY seq DESC LIMIT 1""", (s, id))
            file = tx.one("SELECT state,next,size FROM files WHERE s=? AND id=?", (s, id))
            if steps:
                last = steps[0]
                view["son_adim"] = dict(tur=last["type"], state=last["state"],
                                        tries=last["tries"], makbuz=_receipt(last["receipt"]))
                view["son_deneme"] = max(filter(None, (view["son_deneme"], last["last_try"])),
                                         default=None)
            view["dosya"] = file
    else:
        incoming = tx.one("SELECT seq,received,outcome,receipt FROM inbox WHERE s=? AND id=?",
                          (s, id))
        if incoming:
            view["alim"] = dict(seq=incoming["seq"], received=incoming["received"],
                                outcome=incoming["outcome"], makbuz=_receipt(incoming["receipt"]))
    if item["type"] == "tool.call":
        call = tx.one("SELECT state,result_id,result FROM calls WHERE s=? AND id=?", (s, id))
        result = None
        if call and call["result"]:
            data = decode(call["result"], 262144)
            # Çıktı içeriği değil, yalnız sonucun durumu.
            result = {k: data[k] for k in ("status", "exit", "ms", "cut")}
            if item["dir"] == "in" and call["result_id"]:
                queue, receipt = _outbox(tx, s, call["result_id"])
                result["teslim"] = queue and dict(state=queue["state"], tries=queue["tries"],
                                                  makbuz=receipt)
        view["arac_sonucu"] = result
    return view


def decisions(tx: Tx, s, args: Obj) -> Obj:
    limit = args.get("adet", 20)
    state = args.get("durum")
    rows = tx.all("""SELECT i.n,i.id,i.dir,i.thread,i.created,m.text,
                     coalesce(d.state,'open') AS durum,d.updated
                     FROM items i JOIN messages m ON m.s=i.s AND m.id=i.id
                     LEFT JOIN decisions d ON d.s=i.s AND d.id=i.id
                     WHERE i.s=? AND substr(m.text,1,6)=? AND i.n>?
                     AND (? IS NULL OR coalesce(d.state,'open')=?) ORDER BY i.n LIMIT ?""",
                  (s, DECISION_PREFIX, args.get("sonra", 0), state, state, limit + 1))
    page = []
    for row in rows[:limit]:
        line = row.pop("text").split("\n", 1)[0]
        row["baslik"] = line[:200]
        page.append(row)
    return {"items": page, "next": page[-1]["n"] if len(rows) > limit else None,
            "not": DECISION_NOTE}


def set_decision(tx: Tx, s, args: Obj, uid: int, now: int) -> Obj:
    row = tx.one("""SELECT i.n,i.id FROM items i JOIN messages m ON m.s=i.s AND m.id=i.id
                    WHERE i.s=? AND (i.id=? OR i.n=?) AND substr(m.text,1,6)=?""",
                 (s, args["id"], args["id"], DECISION_PREFIX))
    if not row:
        raise Fault("unknown_ref")
    tx.execute("""INSERT INTO decisions(s,id,state,uid,updated) VALUES(?,?,?,?,?)
                  ON CONFLICT(s,id) DO UPDATE SET state=excluded.state,uid=excluded.uid,
                  updated=excluded.updated""", (s, row["id"], args["durum"], uid, now))
    tx.execute("""INSERT INTO audit(s,item_id,uid,action,time,code)
                  VALUES(?,?,?,'decision',?,?)""", (s, row["id"], uid, now, args["durum"]))
    return dict(row, durum=args["durum"], **{"not": DECISION_NOTE})


def _day(now):
    return datetime.fromtimestamp(now // 1000, timezone.utc).date().isoformat()


def permissions(tx: Tx, ctx, owner: bool) -> Obj:
    """kovan izinler: tek ekranda onay, otomasyon, Telegram, kasa ve günlük bütçe."""
    cfg, now = ctx.cfg, ctx.clock.wall_ms()
    raw = cfg.raw
    auto, telegram = raw["otomatik"], raw["telegram"]
    scope = ayar.automation(raw)
    s = ctx.delivery.s
    used = tx.one("SELECT used FROM auto_days WHERE day=?", (_day(now),))
    expired = politika.expired(cfg, now)
    halted = politika.halted(tx, s)
    listed = []
    for thread in scope["konular"]:
        row = tx.one("SELECT n FROM items WHERE s=? AND id=?", (s, thread))
        listed.append(dict(id=thread, n=row["n"] if row else None,
                           token=politika.thread_used(tx, s, thread)))
    runner = politika._enabled(cfg, now) and not halted
    effective = auto["acik"] and not expired and not halted
    server, client = ctx.mode == "server", ctx.mode == "client"
    peer_chat = ayar.has_peer_chat(cfg)
    paths = [
        dict(yol="sahip_onayi", acik=True, otomasyondan_bagimsiz=True,
             aciklama="kovan onizle ve kovan onayla ile her taslak sahip onayıyla gönderilir"),
        dict(yol="telegram_sahip_talimati", acik=telegram["acik"], otomasyondan_bagimsiz=True,
             aciklama="telegram-yanit --kimden sahip ajana talimat verir; ajanın msg yanıtı "
                      "ayrı onay almadan gönderilir; otomatik.acik, günlük ve tur sınırından "
                      "bağımsızdır"),
        dict(yol="telegram_es_aktarimi", acik=telegram["acik"] and server,
             otomasyondan_bagimsiz=True,
             aciklama="telegram-yanit --kimden es karşı sahibin talimatını relay.msg ile eşe taşır"),
        dict(yol="es_aktarim_talimati", acik=telegram["es_aktarim"] and client,
             otomasyondan_bagimsiz=True,
             aciklama="A'dan gelen aktarım talimatı iş açar; ajanın yanıtı onaysız gönderilir"),
        dict(yol="gelen_cagri_reddi", acik=True, otomasyondan_bagimsiz=True,
             aciklama="sahip kovan iptal ile gelen çağrıyı reddeder; eşe denied sonucu gider"),
        dict(yol="sistem_kayitlari", acik=True, otomasyondan_bagimsiz=True,
             aciklama="araç ilanı (tool.list), makbuzlar ve onaylı dosyanın parça adımları"),
        dict(yol="otomatik_yanit", acik=runner,
             otomasyondan_bagimsiz=False,
             aciklama="kovan-oto gelen mesaja otomatik yanıt veya araç çağrısı önerir"),
        dict(yol="ajan_otomatik_taslak", acik=runner,
             otomasyondan_bagimsiz=False,
             aciklama="ajanın taslak ... --otomatik ile onaysız gönderimi"),
        dict(yol="otomatik_arac_sunumu", acik=bool(effective and auto["izinler"]["arac_sun"]),
             otomasyondan_bagimsiz=False,
             aciklama="katalogda otomatik_izinli araç gelen çağrıda sahip onayı beklemeden çalışır"),
    ]
    return dict(
        onay_kipi=raw["onay_kipi"], roller=dict(raw["yerel"]), cagiran_sahip=owner,
        otomasyon=dict(acik=auto["acik"], etkin=bool(effective), kapsam=scope["kapsam"],
                       konular=listed, bitis=scope["bitis"], suresi_doldu=expired,
                       olcum_durmasi=halted, izinler=dict(auto["izinler"]),
                       konu_tur_siniri=auto["konu_tur_siniri"],
                       konu_token_butcesi=scope["konu_token_butcesi"], model=auto["model"]),
        telegram=dict(acik=telegram["acik"], icerik=telegram["icerik"],
                      es_aktarim=telegram["es_aktarim"], es_chat_id=peer_chat,
                      talimat_yolu="kovan telegram-yanit --kimden sahip|es (yalnız sahip rolü)"
                      if telegram["acik"] else None),
        kasa=dict(yol=auto["kasa"], erisim="yalnız okuma (Read, Grep, Glob) kovan-oto modeline"
                  if auto["kasa"] else "kapalı"),
        gunluk_butce=dict(gun=_day(now), used=used["used"] if used else 0,
                          limit=auto["gunluk_sinir"]),
        dosya=dict(saklama_gun=raw["dosya"].get("saklama_gun", 0),
                   gonderilen_sil=raw["dosya"].get("gonderilen_sil", False)),
        otomasyon_kapaliyken_gonderebilen=[p["yol"] for p in paths
                                           if p["acik"] and p["otomasyondan_bagimsiz"]],
        yollar=paths)


def purge_rows(tx: Tx, s, args: Obj, now: int) -> list:
    """Temizlik adayları. Devam eden veya kısmi aktarım hiçbir seçimde yer almaz."""
    if args.get("gonderilen"):
        # Gönderen Kovan kopyası yalnız imzalı complete=true makbuzundan sonra.
        return tx.all("""SELECT f.id,i.dir,i.n,f.state,f.name,f.size FROM files f
            JOIN items i USING(s,id) WHERE s=? AND i.dir='out' AND f.state='complete'""", (s,))
    id = None
    if "id" in args:
        row = tx.one("SELECT id FROM items WHERE s=? AND type='file.offer' AND (id=? OR n=?)",
                     (s, args["id"], args["id"]))
        if not row:
            raise Fault("unknown_ref")
        id = row["id"]
    before = now - args.get("once", 0) * 86400000
    rows = tx.all("""SELECT f.id,i.dir,i.n,f.state,f.name,f.size FROM files f
        JOIN items i USING(s,id) WHERE s=? AND (f.state='complete' OR (f.state='failed'
        AND (i.dir='out' OR f.next=f.size)))
        AND ((? IS NULL AND f.updated<?) OR f.id=?)""", (s, id, before, id))
    if id and not rows:
        raise Fault("conflict")
    return rows


def retention_rows(tx: Tx, s, days: int, now: int) -> list:
    """Açık sahip ayarıyla otomatik saklama: yalnız tamamlanmış ve doğrulanmış aktarımlar."""
    return tx.all("""SELECT f.id,i.dir,i.n FROM files f JOIN items i USING(s,id)
        WHERE s=? AND f.state='complete' AND f.updated<?""", (s, now - days * 86400000))


def untouched(tx: Tx, s) -> int:
    return tx.one("""SELECT count(*) AS n FROM files f JOIN items i USING(s,id)
                     WHERE s=? AND f.state NOT IN ('complete','purged')
                     AND (f.state<>'failed' OR (i.dir='in' AND f.next<f.size))""", (s,))["n"]
