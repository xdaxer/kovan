"""Tek bildirim işçisi. Sırlar yalnız eşzamanlı HTTPS çağrısında yaşar."""

import asyncio
import http.client
import json
import ssl
import time
import unicodedata
from uuid import UUID

from . import ayar
from .protokol import canonical, decode
from .sozlesme import SCHEMA, Context, Fault

_LABELS = {"message": "mesaj", "call": "araç", "result": "sonuç",
           "file": "dosya", "approval": "onay"}
_PEER_KINDS = {"msg": "message", "tool.call": "call", "tool.result": "result",
               "file.done": "file"}
_DELAYS = (5, 30, 300)
_TIMEOUT = 5


def short_code(item_id: str) -> str:
    try:
        return UUID(item_id).hex[:6]
    except (ValueError, TypeError, AttributeError):
        raise Fault(SCHEMA, "id") from None


def format_notice(kind: str, n: int, limit: int | None) -> str:
    if type(kind) is not str or type(n) is not int or not 0 < n < 2**63:
        raise Fault(SCHEMA)
    if kind == "thread_limit" and limit is None:
        return "Kovan · konu sınırı"
    if kind == "limit" and type(limit) is int and 1 <= limit <= 100000:
        return f"Kovan · sınır {n}/{limit}"
    if kind in _LABELS and limit is None:
        return f"Kovan #{n} · {_LABELS[kind]}"
    raise Fault(SCHEMA)


_REASONS = {"tur": "tur sınırı", "butce": "token bütçesi", "sure": "süre doldu",
            "olcum": "ölçüm yok"}


def format_thread_notice(kind: str, code: str, reason: str | None, count: int | None) -> str:
    """Konu bildirimi. İçerik yok: yalnız kod, sabit neden ve açık madde sayısı."""
    if type(code) is not str or len(code) != 6 or any(c not in "0123456789abcdef" for c in code):
        raise Fault(SCHEMA)
    if kind == "thread_budget" and reason is None and count is None:
        return f"Kovan · konu bütçesi %80 · {code}"
    if (kind == "thread_done" and reason in _REASONS and type(count) is int
            and 0 <= count < 2**63):
        return f"Kovan · konu kapandı · {code} · {_REASONS[reason]} · açık {count}"
    raise Fault(SCHEMA)


def _content(tx, kind, n):
    if kind == "message":
        row = tx.one("""SELECT t.subject,m.text FROM items i JOIN messages m USING(s,id)
                      JOIN threads t ON t.s=m.s AND t.id=m.thread WHERE i.n=?""", (n,))
        if row:
            return f"{row['subject']}\n{row['text']}"
    elif kind == "file":
        row = tx.one("SELECT name,size FROM items JOIN files USING(s,id) WHERE n=?", (n,))
        if row:
            return f"{row['name']} · {row['size']} bayt"
    elif kind in ("call", "result"):
        row = tx.one("SELECT name,args,result FROM items JOIN calls USING(s,id) WHERE n=?", (n,))
        if row and kind == "call":
            return f"{row['name']}\n{row['args'].decode()}"
        if row and row["result"]:
            result = decode(row["result"], 262144)
            code = result["exit"] if result["exit"] is not None else "null"
            return f"{result['status']} · çıkış {code}\n{result['stdout']}"
    raise Fault(SCHEMA)


def _with_content(header, content):
    clean = "".join(c for c in content if c == "\n" or
                    unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp"))
    text = header + "\n" + clean
    return text if len(text) <= 4096 else text[:4095] + "…"


def queue_peer(tx, cfg, stream, record_type, item_id, now):
    kind = _PEER_KINDS.get(record_type)
    if not kind or not ayar.has_peer_chat(cfg):
        return
    # Sonuç çağrının, tamamlanan dosya teklifin yerel numarasını kullanır.
    tx.execute("""INSERT OR IGNORE INTO notices(key,kind,item_n,state,tries,retry_at)
                  SELECT ?,?,n,'pending',0,? FROM items WHERE s=? AND id=?""",
               (f"peer:{kind}:{stream}:{item_id}", kind, now, stream, item_id))


def _post(root, text, deadline, peer):
    try:
        secret = ayar._secret(root / "etc/kovan/telegram.json")
        token = secret["bot_token"]
        chat = secret["es_chat_id" if peer else "chat_id"]
        body = canonical({"chat_id": chat, "text": text})
        tls = ssl.create_default_context()
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=_TIMEOUT, context=tls)
        try:
            conn.set_debuglevel(0)
            conn.connect()
            # DNS veya TLS bütçeyi bitirdiyse arka planda geç POST yapma.
            if time.monotonic() >= deadline:
                return "retry"
            conn.request("POST", f"/bot{token}/sendMessage", body,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status == 429 or 500 <= response.status < 600:
                return "retry"
            if response.status != 200:
                return "failed"
            result = json.loads(response.read(65537))
            if result.get("ok") is True:
                return "sent"
            return "failed"
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return "retry"
    except Exception:
        # HTTP istisnaları istek yolunu, dolayısıyla token'ı içerebilir.
        return "failed"


async def _once(ctx):
    now = ctx.clock.wall_ms()
    row = ctx.store.write(lambda tx: tx.one("""
        SELECT n.key, n.kind, n.item_n, n.tries, n.reason, n.open_count, d.used, i.id
        FROM notices AS n LEFT JOIN auto_days AS d ON d.day=n.day
        LEFT JOIN items AS i ON i.n=n.item_n
        WHERE n.state='pending' AND n.retry_at<=?
        ORDER BY n.retry_at, n.key LIMIT 1""", (now,)))
    if row is None:
        return False
    try:
        peer = row["key"].startswith("peer:")
        if peer and row["kind"] not in _PEER_KINDS.values():
            raise Fault(SCHEMA)
        if row["kind"] == "limit":
            n, limit = row["used"], ctx.cfg.raw["otomatik"]["gunluk_sinir"]
        else:
            n, limit = row["item_n"], None
        if row["kind"] in ("thread_budget", "thread_done"):
            if peer:
                raise Fault(SCHEMA)
            text = format_thread_notice(row["kind"], short_code(row["id"]), row["reason"],
                                        row["open_count"])
        else:
            text = format_notice(row["kind"], n, limit)
        if row["kind"] in _LABELS:
            text += " · " + short_code(row["id"])
        if ctx.cfg.raw["telegram"].get("icerik") and row["kind"] in _PEER_KINDS.values():
            content = ctx.store.write(lambda tx: _content(tx, row["kind"], n))
            text = _with_content(text, content)
        deadline = time.monotonic() + _TIMEOUT
        state = await asyncio.wait_for(
            asyncio.to_thread(_post, ctx.root, text, deadline, peer), _TIMEOUT)
    except asyncio.TimeoutError:
        state = "retry"
    except Fault:
        state = "failed"

    tries = row["tries"]
    retry_at = 0
    if state == "retry":
        if tries < len(_DELAYS):
            state = "pending"
            retry_at = ctx.clock.wall_ms() + 1000 * _DELAYS[tries]
        else:
            state = "failed"
    ctx.store.write(lambda tx: tx.execute("""
        UPDATE notices SET state=?, tries=tries+1, retry_at=?
        WHERE key=? AND state='pending' AND tries=?""",
        (state, retry_at, row["key"], tries)))
    return True


async def deliver(ctx: Context) -> None:
    while not ctx.stop.is_set():
        try:
            if ctx.cfg.raw["telegram"]["acik"] and await _once(ctx):
                continue
        except Fault:
            # Depo geçici olarak yazılamıyorsa teslim döngüsünü etkileme.
            pass
        try:
            await asyncio.wait_for(ctx.stop.wait(), 1)
        except asyncio.TimeoutError:
            pass
