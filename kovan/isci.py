"""Tek seferde tek süreç grubu çalıştıran yerel araç işçisi."""

import asyncio
import codecs
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

from . import ayar, protokol
from .araclar import Plan, data_file, plan, read_catalog
from .cerceve import read_frame, write_frame
from .sozlesme import CLOSED, SCHEMA, TIMEOUT, Fault, Obj
from kovan.sozlesme import SERVICE_USER

_SOCKET = Path("/run/kovan-arac.sock")
_CATALOG = Path("/etc/kovan/araclar.json")
_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "UTC"}


def _empty(status):
    return {"status": status, "stdout": "", "stderr": "", "exit": None, "ms": 0, "cut": False}


def _kill(pid, sig):
    with suppress(ProcessLookupError):
        os.killpg(pid, sig)


def _collect(proc, spec, start, stop):
    result = _empty("failed")
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    truncated = set()
    left = spec.max_output
    deadline = start + spec.timeout_s
    terminating = killed = False
    with selectors.DefaultSelector() as pipes:
        for key in buffers:
            pipes.register(getattr(proc, key), selectors.EVENT_READ, key)
        while pipes.get_map() or proc.poll() is None:
            now = time.monotonic()
            if not terminating and (stop.is_set() or now >= deadline):
                terminating = True
                result["status"] = "timeout" if now >= deadline else "interrupted"
                _kill(proc.pid, signal.SIGTERM)
                deadline = now + 1
            elif terminating and not killed and now >= deadline:
                _kill(proc.pid, signal.SIGKILL)
                killed = True
                deadline = now + 1
            elif killed and now >= deadline:
                # Grup dışında kalmış bir boru yazıcısı işçiyi kilitlemesin.
                result["cut"] = bool(pipes.get_map()) or result["cut"]
                break
            for key, _ in pipes.select(max(0, min(0.05, deadline - now))):
                chunk = os.read(key.fd, 16384)
                if not chunk:
                    pipes.unregister(key.fd)
                    continue
                buffers[key.data].extend(chunk[:left])
                if len(chunk) > left:
                    truncated.add(key.data)
                left = max(0, left - len(chunk))

    result["exit"] = proc.wait()
    if not terminating and proc.returncode == 0:
        result["status"] = "ok"
    result["ms"] = int((time.monotonic() - start) * 1000)
    # U+FFFD bozuk baytları genişletebilir. İkinci sınır UTF-8 çıktısında.
    left = spec.max_output
    for key, data in buffers.items():
        # Kırpmanın ortadan böldüğü son karakter bozuk girdi sayılmaz.
        text, _ = codecs.utf_8_decode(data, "replace", key not in truncated)
        encoded = text.encode()
        if key in truncated or len(encoded) > left:
            result["cut"] = True
        result[key] = encoded[:left].decode("utf-8", "ignore")
        left -= len(result[key].encode())
    return result


def _execute(spec, stop):
    if stop.is_set():
        return _empty("interrupted")
    start = time.monotonic()
    try:
        if not os.access(spec.argv[0], os.X_OK):
            return _empty("failed")
        # Şema değerlerinde / olamaz. Sadece sabit dosya yollarına izin ver.
        paths = [path for arg in spec.argv[1:] if "/" in arg
                 and (path := data_file(arg, spec.cwd))]
        launcher = Path(__file__).with_name("_landlock.py")
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", str(launcher), str(len(paths)), *paths, *spec.argv],
            cwd=spec.cwd, env=_ENV, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
            close_fds=True, start_new_session=True,
        )
    except (OSError, ValueError, Fault):
        return _empty("failed")
    with proc:
        try:
            return _collect(proc, spec, start, stop)
        finally:
            # Ana süreç erken çıkmış, bir alt süreç borularını kapatmış olabilir.
            _kill(proc.pid, signal.SIGKILL)


async def run(plan: Plan) -> Obj:
    """call_id RPC sınırında eklenir. İptalde temizliği bekle."""
    stop = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(_execute, plan, stop))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        await task
        raise


def _validate_call(call):
    if (type(call) is not dict or call.keys() != {"call_id", "rev", "name", "args"}
            or type(call["call_id"]) is not str or not protokol._ID.fullmatch(call["call_id"])):
        raise Fault(SCHEMA, "call")
    protokol.validate_data("tool.call", {"name": call["name"], "rev": call["rev"],
                                          "args": call["args"], "thread": None})


async def _perform(call, reader):
    _validate_call(call)
    if reader.at_eof():
        raise Fault(CLOSED)
    try:
        # İşçi ayarlar.json okuyamaz. Kovand'ın kasa denetiminden geçen
        # tanımın tüm özel alanlarını da içeren rev burada tekrar sınanır.
        spec = plan(read_catalog(_CATALOG), call)
    except Fault:
        return dict(_empty("invalid"), call_id=call["call_id"])
    work = asyncio.create_task(run(spec))
    disconnected = asyncio.create_task(reader.read(1))
    try:
        done, _ = await asyncio.wait((work, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if disconnected in done:
            raise Fault(CLOSED)
        return dict(work.result(), call_id=call["call_id"])
    finally:
        work.cancel()
        disconnected.cancel()
        await asyncio.gather(work, disconnected, return_exceptions=True)


async def _handle(reader, writer):
    try:
        peer = ayar.peercred(writer.get_extra_info("socket"))
        ayar.check_service(peer, SERVICE_USER)
        req = await asyncio.wait_for(read_frame(reader), 5)
        rid = req.get("rid")
        if type(rid) is not str or not protokol._ID.fullmatch(rid):
            raise Fault(SCHEMA)
        reply = {"v": 1, "rid": rid, "ok": False, "data": None, "error": None}
        try:
            if (req.keys() != {"v", "rid", "op", "args"} or type(req["v"]) is not int
                    or req["v"] != 1 or req["op"] != "run"):
                raise Fault(SCHEMA)
            data = await _perform(req["args"], reader)
            protokol.validate_data("tool.result", data)
            reply.update(ok=True, data=data)
        except Fault as exc:
            if exc.code == CLOSED:
                return
            reply["error"] = {"code": exc.code, "field": exc.field}
        await asyncio.wait_for(write_frame(writer, reply), 30)
    except (OSError, Fault, asyncio.TimeoutError):
        pass
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def _serve(sock):
    loop = asyncio.get_running_loop()
    while True:
        client, _ = await loop.sock_accept(sock)
        try:
            reader, writer = await asyncio.open_unix_connection(sock=client)
        except BaseException:
            client.close()
            raise
        await _handle(reader, writer)


async def request(call: Obj) -> Obj:
    _validate_call(call)
    ayar.check_socket(_SOCKET, SERVICE_USER)
    rid = str(uuid.uuid4())
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(_SOCKET), 5)
        try:
            ayar.check_server(writer.get_extra_info("socket"), "kovan-arac")
            await asyncio.wait_for(write_frame(writer, {
                "v": 1, "rid": rid, "op": "run", "args": call,
            }), 5)
            # Tek yanıt 60 sn çalışma + TERM beklemesinden sonra gelebilir.
            reply = await asyncio.wait_for(read_frame(reader), 65)
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
    except asyncio.TimeoutError:
        raise Fault(TIMEOUT) from None
    except OSError:
        raise Fault(CLOSED) from None
    if (reply.keys() != {"v", "rid", "ok", "data", "error"} or type(reply["v"]) is not int
            or reply["v"] != 1 or reply["rid"] != rid or reply["ok"] is not True
            or reply["error"] is not None):
        raise Fault(SCHEMA)
    data = reply["data"]
    protokol.validate_data("tool.result", data)
    if data["call_id"] != call["call_id"]:
        raise Fault(SCHEMA, "call_id")
    return data


def main() -> int:
    try:
        ayar.check_service(ayar.Peer(os.geteuid(), os.getegid(), os.getpid()), "kovan-arac")
        with ayar.activation(_SOCKET, SERVICE_USER) as sock:
            asyncio.run(_serve(sock))
    except (OSError, Fault):
        return 1
    return 0
