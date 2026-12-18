import asyncio
import io
import json
import os
import shlex
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

from kovan import oto
from kovan.sozlesme import Fault
from tests.destek import DATA, HEX, ID, temp_root

BASE = Path(__file__).resolve().parents[1]
# Claude sonucunda ek alanlar da bulunur. Koşucu yalnız token sayılarını taşır.
USAGE = dict(input_tokens=11, output_tokens=7, cache_read_input_tokens=3,
             cache_creation_input_tokens=0, server_tool_use={"web_search_requests": 0},
             service_tier="standard")
MEASURED = dict(input_tokens=11, output_tokens=7, cache_read_input_tokens=3,
                cache_creation_input_tokens=0)


class Hook(unittest.TestCase):
    def test_deploy(self):
        design = (BASE/"TASARIM.md").read_text()
        prompt = design.split("### 9.5 Sistem istemi\n\n")[1].split("\n\n")[0]
        self.assertEqual((BASE/"deploy/oto/system.txt").read_text(),
                         "\n".join(line[2:] for line in prompt.splitlines())+"\n")
        settings = json.loads((BASE/"deploy/oto/settings.json").read_text())
        self.assertEqual(settings, {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
            dict(type="command", command="/opt/kovan/venv/bin/kovan-oto --izin-denetle", timeout=5)
        ]}]}})
        fence = chr(96)*3
        command = design.split("### 9.4 ")[1].split(fence+"text\n")[1].split(fence)[0]
        self.assertEqual(oto._argv("opus", "/home/ajan/kasa"),
                         shlex.split(command.replace("\\\n", "")))
        args = oto._argv("opus", None)
        self.assertNotIn("--add-dir", args)
        self.assertNotIn("Read", args)
        self.assertEqual(args[args.index("--tools")+1], "Bash")

    def test_commands(self):
        for cmd in oto.COMMANDS:
            def bash(command, **args):
                return oto.check_tool(dict(tool_name="Bash", tool_input=dict(command=command, **args)), None)
            self.assertTrue(bash(cmd))
            self.assertFalse(bash(cmd, run_in_background=True))
            for extra in (" ", "\n", " | x", " >out", " && x", " --help", ";x", "&"):
                self.assertFalse(bash(cmd+extra))
            self.assertFalse(bash("PATH=/tmp " + cmd))
        for name in ("Write", "Edit", "NotebookEdit", "Agent", "mcp__x", "WebFetch", "X"):
            self.assertFalse(oto.check_tool(dict(tool_name=name, tool_input={}), None))

    def test_paths(self):
        with temp_root() as root:
            vault = root/"vault"
            vault.mkdir()
            (vault/"file").touch()
            (vault/".git").mkdir()
            (vault/".git/config").touch()
            (vault/"symlink").symlink_to(vault/"file")
            (vault/"alias").symlink_to(vault)
            def check(name, **args):
                return oto.check_tool(dict(tool_name=name, tool_input=args), vault)
            self.assertTrue(check("Read", file_path=str(vault/"file")))
            for path in (vault/"../vault/file", vault/"alias/file", vault/"symlink",
                         vault/".git/config", root/"file", "file", str(vault)+"//file"):
                self.assertFalse(check("Read", file_path=str(path)), path)
            self.assertTrue(check("Glob", path=str(vault), pattern="**/*.md"))
            self.assertTrue(check("Grep", path=str(vault), pattern="abc"))
            self.assertFalse(check("Grep", path=str(vault), pattern="abc", follow=True))
            for pattern in ("../x", "/x", "x/../a", ".git/*", "{..,x}/*"):
                self.assertFalse(check("Glob", path=str(vault), pattern=pattern))
            self.assertFalse(oto.check_tool(dict(tool_name="Read",
                             tool_input={"file_path": str(vault/"file")}), None))

    def test_excluded_paths(self):
        with temp_root() as root:
            vault = root/"vault"
            (vault/"notes/kisisel").mkdir(parents=True)
            (vault/"notes/genel").mkdir(parents=True)
            (vault/"notes/kisisel/a.md").touch()
            (vault/"notes/genel/b.md").touch()
            (vault/"gizli.md").touch()
            excluded = ["notes/kisisel", "gizli.md"]
            def check(name, **args):
                return oto.check_tool(dict(tool_name=name, tool_input=args), vault, excluded)
            self.assertTrue(check("Read", file_path=str(vault/"notes/genel/b.md")))
            self.assertFalse(check("Read", file_path=str(vault/"notes/kisisel/a.md")))
            self.assertFalse(check("Read", file_path=str(vault/"gizli.md")))
            self.assertTrue(check("Grep", path=str(vault/"notes/genel"), pattern="x"))
            # Hariç yolu içine alan üst klasörde arama yapılamaz.
            for path in (vault, vault/"notes", vault/"notes/kisisel"):
                self.assertFalse(check("Grep", path=str(path), pattern="x"), path)
                self.assertFalse(check("Glob", path=str(path), pattern="**/*.md"), path)
            # Bozuk liste öğesi her şeyi reddeder.
            self.assertFalse(oto.check_tool(dict(tool_name="Read",
                             tool_input={"file_path": str(vault/"notes/genel/b.md")}), vault, ["../x"]))

    def test_hook_reads_excluded_from_env(self):
        with temp_root() as root:
            vault = root/"vault"
            (vault/"ozel").mkdir(parents=True)
            (vault/"ozel/a.md").touch()
            raw = json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(vault/"ozel/a.md")}}).encode()
            for env, decision in (({"KOVAN_KASA": str(vault)}, "allow"),
                                  ({"KOVAN_KASA": str(vault), "KOVAN_KASA_HARIC": '["ozel"]'}, "deny"),
                                  ({"KOVAN_KASA": str(vault), "KOVAN_KASA_HARIC": '{"x":1}'}, "deny")):
                out = io.StringIO()
                with patch.dict("os.environ", env, clear=False), \
                        patch("sys.stdin", io.TextIOWrapper(io.BytesIO(raw))), redirect_stdout(out), \
                        patch("sys.argv", ["kovan-oto", "--izin-denetle"]):
                    self.assertEqual(oto.main(), 0)
                self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], decision)

    def test_explicit_deny(self):
        for raw in (b"x", b"{}", b'{"tool_name":"Bash","tool_input":{"command":"id"}}'):
            out = io.StringIO()
            with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(raw))), redirect_stdout(out), \
                    patch("sys.argv", ["kovan-oto", "--izin-denetle"]):
                self.assertEqual(oto.main(), 0)
            self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_lock(self):
        with temp_root() as root:
            with oto.runner_lock(root):
                with self.assertRaisesRegex(Fault, "busy"), oto.runner_lock(root):
                    self.fail("iki koşucu")
            with oto.runner_lock(root):
                self.assertEqual((root/"kovan-oto.lock").stat().st_mode & 0o777, 0o600)


class Runner(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = stack.enter_context(temp_root())
        self.program = self.root/"claude"
        (self.root/"empty").mkdir()
        stack.enter_context(patch.dict(os.environ, dict(PATH=str(self.root), BASH_ENV="secret",
                                                       KOVAN_SECRET="secret"), clear=True))
        stack.enter_context(patch.object(oto, "PROFILE", self.root))
        stack.enter_context(patch.object(oto, "_profile"))
        self.job = dict(lease="secret", trigger_id=ID, policy_rev=HEX, model="opus", kasa=None,
                        permissions={"mesaj": True}, message=DATA["msg"], tools=[])

    def fake(self, script):
        self.program.write_text(f"#!{sys.executable} -B\n" + """
import os, sys, json, time
data = json.load(sys.stdin)
assert set(data) == {"message","permissions","tools"}
assert "secret" not in repr(os.environ) + repr(data) + repr(sys.argv)
assert "İleti" not in repr(sys.argv)
assert os.path.basename(os.getcwd()) == "empty"
""" + script)
        self.program.chmod(0o700)

    def respond(self, result, error=False, usage=USAGE):
        doc = dict(type="result", subtype="success", is_error=error, result=result, total_cost_usd=0.01)
        if usage is not None:
            doc["usage"] = usage
        self.fake(f"print({json.dumps(doc)!r})")

    async def test_actions(self):
        for action in (dict(type="none"), dict(type="msg", text="öneri"),
                       dict(type="sor", text="öneri", neden="özel"),
                       {"type": "tool.call", "name": "saat", "args": {}}):
            self.respond(json.dumps(action))
            with patch.object(oto.ipc, "call", AsyncMock()) as rpc:
                await oto._work(self.job)
                rpc.assert_awaited_once_with("job.finish", dict(
                    lease="secret", trigger_id=ID, policy_rev=HEX, action=action, usage=MEASURED))

    async def test_malformed(self):
        for data in ('{"type":"none"}{}', '{"type":"none","type":"none"}', '[]', 'x',
                     '{"type":"sor","text":"x"}', '{"type":"msg","text":"x","path":"/"}',
                     '{"type":"tool.call","name":"x","args":[]}', '{"type":"file"}'):
            self.respond(data)
            with patch.object(oto.ipc, "call", AsyncMock()) as rpc:
                await oto._work(self.job)
                rpc.assert_awaited_once_with("job.fail", dict(lease="secret", trigger_id=ID,
                                                              code="schema", usage=MEASURED))
        self.respond('{"type":"none"}', error=True)
        with self.assertRaises(Fault):
            await oto.invoke(self.job)

    async def test_v11_usage_passthrough(self):
        cases = [
            # (çıktı, beklenen çağrı, beklenen usage)
            (dict(result='{"type":"none"}'), "job.finish", MEASURED),
            (dict(result='{"type":"none"}', usage=None), "job.finish", None),
            (dict(result='{"type":"none"}', usage={"input_tokens": -1, "output_tokens": 1}),
             "job.finish", None),
            (dict(result='{"type":"none"}', usage={"input_tokens": "1", "output_tokens": 1}),
             "job.finish", None),
            (dict(result='{"type":"none"}', usage={"output_tokens": 1}), "job.finish", None),
            (dict(result='{"type":"none"}', error=True), "job.fail", MEASURED),
            (dict(result='{"type":"file"}'), "job.fail", MEASURED),
        ]
        for output, op, usage in cases:
            with self.subTest(output=output):
                self.respond(**output)
                with patch.object(oto.ipc, "call", AsyncMock()) as rpc:
                    await oto._work(self.job)
                (name, args), _ = rpc.await_args
                self.assertEqual(name, op)
                self.assertIn("usage", args)
                self.assertEqual(args["usage"], usage)

    async def test_v11_usage_on_nonzero_exit_and_not_started(self):
        doc = dict(type="result", subtype="error", is_error=True, result="",
                   usage=dict(input_tokens=4, output_tokens=0))
        self.fake(f"print({json.dumps(doc)!r})\nsys.exit(1)")
        with patch.object(oto.ipc, "call", AsyncMock()) as rpc:
            await oto._work(self.job)
        rpc.assert_awaited_once_with("job.fail", dict(lease="secret", trigger_id=ID, code="internal",
                                                      usage=dict(input_tokens=4, output_tokens=0)))
        # Profil denetimi model başlamadan durursa usage alanı hiç gönderilmez.
        with patch.object(oto, "_profile", side_effect=Fault("policy")), \
                patch.object(oto.ipc, "call", AsyncMock()) as rpc:
            await oto._work(self.job)
        rpc.assert_awaited_once_with("job.fail", dict(lease="secret", trigger_id=ID, code="policy"))

    async def test_v11_rejected_finish_reports_usage(self):
        self.respond('{"type":"msg","text":"x"}')
        calls = []

        async def call(op, args):
            calls.append((op, args))
            if op == "job.finish":
                raise Fault("policy", "kapsam")
            return {}
        with patch.object(oto.ipc, "call", call):
            await oto._work(self.job)
        self.assertEqual([op for op, _ in calls], ["job.finish", "job.fail"])
        self.assertEqual(calls[1][1], dict(lease="secret", trigger_id=ID, code="policy",
                                           usage=MEASURED))

    async def test_timeout(self):
        self.fake("time.sleep(30)")
        self.assertEqual(oto.TIMEOUT, 600)
        with patch.object(oto, "TIMEOUT", 0.1), self.assertRaisesRegex(Fault, "timeout"):
            await asyncio.wait_for(oto.invoke(self.job), 3)

    async def test_overflow(self):
        for stream, size in (("stdout", 1048577), ("stderr", 65537)):
            self.fake(f"sys.{stream}.write('x'*{size})\nsys.{stream}.flush()\ntime.sleep(30)")
            with self.assertRaisesRegex(Fault, "too_large"):
                await asyncio.wait_for(oto.invoke(self.job), 3)

    async def test_f1_record_fault_keeps_model(self):
        from contextlib import asynccontextmanager
        from kovan.sozlesme import Event
        started, resume = asyncio.Event(), asyncio.Event()
        calls = []

        async def events():
            await started.wait()
            yield Event(1, "fault", "00000000-0000-4000-8000-000000000002", 0)
            resume.set()
            await asyncio.Event().wait()

        @asynccontextmanager
        async def watch(after):
            yield events()

        async def invoke(job, meter=None):
            started.set()
            await resume.wait()
            return {"type": "none"}

        async def call(op, args):
            if op == "job.take":
                if calls:
                    raise StopAsyncIteration
                return self.job
            calls.append(op)

        with (patch.object(oto.ipc, "watch", watch), patch.object(oto.ipc, "call", call),
              patch.object(oto, "invoke", invoke), self.assertRaises(StopAsyncIteration)):
            await asyncio.wait_for(oto._session(), 2)
        self.assertEqual(calls, ["job.finish"])

    async def test_policy_interrupts_running_model(self):
        from contextlib import asynccontextmanager
        from kovan.sozlesme import Event

        self.fake("open('started','w').close()\ntime.sleep(30)")
        events = asyncio.Queue()
        completed = asyncio.Event()
        trace = []

        async def receive():
            while True:
                yield await events.get()

        @asynccontextmanager
        async def watch(after):
            trace.append("watch")
            yield receive()

        async def call(op, args):
            trace.append(op)
            if op == "job.take":
                return {} if completed.is_set() else self.job
            if op == "job.fail":
                self.assertEqual(args["code"], "policy")
                completed.set()
            return {}

        async def interrupt():
            while not (self.root/"empty/started").exists():
                await asyncio.sleep(0.01)
            await events.put(Event(1, "message", ID, 0))
            await events.put(Event(2, "policy", None, 0))
            await completed.wait()

        with patch.object(oto.ipc, "watch", watch), patch.object(oto.ipc, "call", call):
            task = asyncio.create_task(oto._session())
            try:
                await asyncio.wait_for(interrupt(), 3)
                self.assertEqual(trace[:3], ["watch", "job.take", "job.fail"])
                self.assertNotIn("job.finish", trace)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
