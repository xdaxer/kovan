import asyncio
import os
import shutil
import signal
import socket
import sys
import unittest
from contextlib import suppress
from unittest.mock import patch

from kovan import ayar, isci
from kovan.araclar import Plan, catalog, plan
from kovan.cerceve import read_frame, write_frame
from kovan.protokol import canonical, validate_data
from kovan.sozlesme import Fault
from tests.destek import HEX, ID, TOOL, temp_root


class WorkerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        context = temp_root()
        self.root = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.path = self.root / "etc/kovan/araclar.json"
        self.socket = self.root / "run/kovan-arac.sock"
        for fake in (patch.object(ayar.SYSTEM, "strict", False),
                     patch.object(isci, "_SOCKET", self.socket),
                     patch.object(isci, "_CATALOG", self.path)):
            fake.start()
            self.addCleanup(fake.stop)

    def sample(self, program="printenv", *args):
        exe = self.root / program
        if not exe.exists():
            shutil.copy("/usr/bin/" + program, exe)
        tool = dict(TOOL, argv=[str(exe), *args], cwd=str(self.root), timeout_s=3, max_output=1024)
        self.path.write_bytes(canonical({"surum": 1, "araclar": [tool]}))
        self.path.chmod(0o640)
        cat = catalog(self.path)
        return dict(call_id=ID, name="saat", rev=cat.rev, args={})

    def spec(self, script, timeout=5, limit=256):
        # Yalnız run() birim testinde boru/sinyal üreten süreç. Kataloğa girmez.
        return Plan([sys.executable, "-B", "-c", script], str(self.root), timeout, limit)

    async def test_f1_worker_cannot_read_unlisted_file(self):
        (self.root / "private").write_text("unlisted")
        (self.root / "listed").write_text("allowed")
        spec = self.spec("""
import sys
print(open(sys.argv[1]).read())
try:
    print(open('private').read())
except PermissionError:
    print('blocked')
""")
        spec.argv.append("./listed")
        result = await isci.run(spec)
        self.assertEqual(result["stdout"].splitlines(), ["allowed", "blocked"])

    async def test_environment(self):
        call = self.sample()
        with patch.dict(os.environ, {"KOVAN_SECRET": "hidden"}):
            result = await isci.run(plan(catalog(self.path), call))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(set(result["stdout"].splitlines()), {"PATH=/usr/bin:/bin", "LANG=C.UTF-8", "TZ=UTC"})
        self.assertEqual((result["exit"], result["stderr"], result["cut"]), (0, "", False))
        validate_data("tool.result", dict(result, call_id=ID))

    async def test_fds_stdin_session_and_cwd(self):
        with (self.root / "test").open("wb") as f:
            os.set_inheritable(f.fileno(), True)
            result = await isci.run(self.spec(f"""
import os
assert os.read(0, 1) == b''
assert os.getpid() == os.getsid(0)
assert not os.path.exists('/proc/self/fd/{f.fileno()}')
print(os.getcwd())
"""))
        self.assertEqual(result["stdout"].strip(), str(self.root))
        self.assertEqual(result["status"], "ok")

    async def test_exit_signal_and_missing(self):
        for script, code in (("raise SystemExit(23)", 23),
                             ("import os; os.kill(os.getpid(), 15)", -signal.SIGTERM)):
            result = await isci.run(self.spec(script))
            self.assertEqual((result["status"], result["exit"]), ("failed", code))
        result = await isci.run(Plan([str(self.root/"missing")], str(self.root), 1, 256))
        self.assertEqual(result, {"status": "failed", "exit": None, "ms": 0,
                                  "stdout": "", "stderr": "", "cut": False})

    async def test_timeout_term_then_kill(self):
        result = await isci.run(self.spec("""
import signal, time, os
signal.signal(signal.SIGTERM, lambda *_: os.write(2, b'term'))
time.sleep(30)
""", timeout=1))
        self.assertEqual((result["status"], result["exit"], result["stderr"]),
                         ("timeout", -signal.SIGKILL, "term"))
        self.assertGreaterEqual(result["ms"], 2000)
        self.assertLess(result["ms"], 5000)

    async def test_both_pipes(self):
        result = await isci.run(self.spec("""
import os
for _ in range(128):
    os.write(2, b'e'*65536)
    os.write(1, b'o'*65536)
""", limit=32768))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["stdout"]) + len(result["stderr"]), 32768)
        self.assertTrue(result["cut"])
        validate_data("tool.result", dict(result, call_id=ID))

    async def test_utf8(self):
        result = await isci.run(self.spec("import os; os.write(1, b'\\xff'); os.write(2,b'err')"))
        self.assertEqual((result["stdout"], result["stderr"], result["cut"]), ("�", "err", False))
        result = await isci.run(self.spec("import os; os.write(2, b'\\xff'*256)"))
        self.assertEqual(result["stderr"], "�"*85)
        self.assertTrue(result["cut"])
        result = await isci.run(self.spec("import os; os.write(1, b'a'*255+'ş'.encode())"))
        self.assertEqual(result["stdout"], "a"*255)
        self.assertTrue(result["cut"])
        result = await isci.run(self.spec("import os; os.write(1, b'a'*253+'🙂'.encode())"))
        self.assertEqual(result["stdout"], "a"*253)
        self.assertTrue(result["cut"])

    async def test_disconnected_before_run(self):
        call = self.sample()
        reader = asyncio.StreamReader()
        reader.feed_eof()
        with patch.object(isci, "run") as work, self.assertRaises(Fault):
            await isci._perform(call, reader)
        work.assert_not_called()

    async def test_disconnect_stops_group(self):
        spec = self.spec("""
import os, time, signal
from pathlib import Path
def finish(*_):
    Path('stopped').touch()
    os._exit(0)
if os.fork() == 0:
    signal.signal(signal.SIGTERM, finish)
    Path('ready').touch()
    time.sleep(30)
else:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.wait()
""")
        reader = asyncio.StreamReader()
        call = self.sample()
        with patch.object(isci, "plan", return_value=spec):
            task = asyncio.create_task(isci._perform(call, reader))
            try:
                for _ in range(100):
                    if (self.root/"ready").exists():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue((self.root/"ready").exists())
            finally:
                reader.feed_eof()
                with self.assertRaises(Fault):
                    await asyncio.wait_for(task, 3)
        self.assertTrue((self.root/"stopped").exists())

    async def test_rpc_and_revalidation(self):
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.socket))
            server.listen()
            server.setblocking(False)
            self.socket.chmod(0o660)
            with patch.object(ayar, "check_service") as service, patch.object(ayar, "check_server"):
                task = asyncio.create_task(isci._serve(server))
                try:
                    call = self.sample()
                    result = await isci.request(call)
                    self.assertEqual((result["call_id"], result["status"]), (ID, "ok"))
                    self.sample("printenv", "LANG")
                    self.assertEqual((await isci.request(call))["status"], "invalid")
                    call = self.sample("printenv", "LANG")
                    self.assertEqual((await isci.request(call))["stdout"], "C.UTF-8\n")
                    for changes in ({"args": {"x": 1}}, {"name": "yok"}, {"rev": HEX}):
                        result = await isci.request(dict(call, **changes))
                        self.assertEqual(result["status"], "invalid")
                        self.assertIsNone(result["exit"])
                    self.path.write_bytes(b"{")
                    self.assertEqual((await isci.request(call))["status"], "invalid")
                    self.assertEqual(service.call_count, 7)
                    self.assertEqual(service.call_args.args[1], "kovand")
                finally:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    async def test_reject_extra_fields(self):
        call = self.sample()
        for key in ("argv", "cwd", "timeout_s", "max_output", "env", "uid"):
            with self.assertRaises(Fault):
                await isci.request(dict(call, **{key: 1}))
        left, right = socket.socketpair()
        r, w = await asyncio.open_unix_connection(sock=left)
        sr, sw = await asyncio.open_unix_connection(sock=right)
        try:
            with patch.object(ayar, "check_service"), patch.object(isci, "run") as run:
                await write_frame(w, {"v": 1, "rid": ID, "op": "run", "args": dict(call, argv=[])})
                await isci._handle(sr, sw)
                reply = await read_frame(r)
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["error"]["code"], "schema")
                run.assert_not_called()
        finally:
            w.close()
            await w.wait_closed()
