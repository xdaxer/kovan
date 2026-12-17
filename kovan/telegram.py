"""Tek bildirim işçisi. Sırlar yalnız eşzamanlı HTTPS çağrısında yaşar."""

import asyncio
import http.client
import json
import re
import ssl
import time

from .ayar import read_json
from .protokol import canonical
from .sozlesme import SCHEMA, Context, Fault

_LABELS = {"message": "mesaj", "call": "araç", "result": "sonuç",
           "file": "dosya", "approval": "onay"}
_DELAYS = (5, 30, 300)
_TIMEOUT = 5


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


def _post(root, text, deadline):
    try:
        secret = read_json(root / "etc/kovan/telegram.json", "telegram")
        token, chat = secret["bot_token"], secret["chat_id"]
        if (secret.keys() != {"bot_token", "chat_id"}
                or not re.fullmatch(r"[A-Za-z0-9:_-]{1,256}", token)
                or not re.fullmatch(r"-?[1-9][0-9]*", chat)):
            return "failed"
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
        SELECT n.key, n.kind, n.item_n, n.tries, d.used
        FROM notices AS n LEFT JOIN auto_days AS d ON d.day=n.day
        WHERE n.state='pending' AND n.retry_at<=?
        ORDER BY n.retry_at, n.key LIMIT 1""", (now,)))
    if row is None:
        return False
    try:
        if row["kind"] == "limit":
            n, limit = row["used"], ctx.cfg.raw["otomatik"]["gunluk_sinir"]
        else:
            n, limit = row["item_n"], None
        text = format_notice(row["kind"], n, limit)
        deadline = time.monotonic() + _TIMEOUT
        state = await asyncio.wait_for(
            asyncio.to_thread(_post, ctx.root, text, deadline), _TIMEOUT)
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
