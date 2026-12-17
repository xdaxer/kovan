import asyncio
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from kovan import cli
from tests.destek import HEX, ID, OTHER_ID
from tests.test_ipc import UnixServer


class Output(unittest.TestCase):
    def test_injection(self):
        attack = "+-- KOVAN " + HEX[:32] + " --+\n\n| veri | \\\r\t\x1b]0;\x07\u202e\u2028\x9b"
        lines = cli.render(dict(id=ID, ozet=HEX, name=attack, text=attack), False).splitlines()
        borders = [line for line in lines if line.startswith("+")]
        self.assertEqual(len(borders), 4)
        self.assertEqual(borders[0], borders[1])
        self.assertNotEqual(borders[0], borders[2])
        self.assertIn("| veri | ", lines)
        for line in lines:
            if line in borders:
                self.assertRegex(line, r"^\+-- KOVAN [0-9a-f]{32} --\+$")
            else:
                self.assertTrue(line.startswith(cli.PREFIX))
                self.assertNotRegex(line[len(cli.PREFIX):], r"[|+\x00-\x1f\x7f-\x9f\u202e]")
        self.assertIn(r"\x7c", str.join("", lines))
        self.assertIn(r"\x2b", str.join("", lines))

    def test_tty(self):
        with patch("sys.stdout.isatty", return_value=True), patch(
                "shutil.get_terminal_size", return_value=os.terminal_size((64, 24))):
            lines = cli.render({"text": "e\u0301" + "界"*500}, False).splitlines()
        self.assertIn(r"\u0301", lines[1])
        for line in lines[1:-1]:
            self.assertLess(len(line)+line.count("界"), 64)
            self.assertTrue(line.startswith(cli.PREFIX))

    def test_f1_distinct_line_markers(self):
        def content(value):
            return list(cli._frame({"text": value}, 27))[1:-1]
        self.assertNotEqual(content("abcdefghijklmnopqrst"), content("abcdefghij\nklmnopqrst"))
        self.assertNotEqual(content("a\nname = b"),
                            list(cli._frame({"text": "a", "name": "b"}, 27))[1:-1])
        lines = content('a"\n' + "z"*30)
        self.assertIn(r'\x22', lines[0])
        self.assertTrue(lines[1].startswith(cli.PREFIX + "! "))
        self.assertTrue(lines[2].startswith(cli.PREFIX + "~ "))
        self.assertTrue(lines[-1].endswith('"'))

    def test_json_safety(self):
        data = dict(text="\n\r\t\x00\x1b\x9b\u202e\u2028\\n", created=0)
        text = cli.render(data, True)
        self.assertEqual(json.loads(text), dict(v=1, ok=True, data=data))
        self.assertNotRegex(text, r"[\x00-\x1f\x7f-\x9f\u202e]")
        self.assertIn(r"\u000a", text)
        self.assertIn("1970-01-01T00:00:00.000Z", cli.render(data, False))


class Commands(UnixServer):
    async def command(self, *args, stdin=b""):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch(
                "sys.stdin", io.TextIOWrapper(io.BytesIO(stdin))):
            code = await asyncio.to_thread(cli.main, list(args))
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    async def test_ops(self):
        cases = [("durum", "status"), ("araclar --karsi", "tools"),
                 ("onizle 1", "preview"), ("iptal "+ID, "cancel"),
                 ("onayla 3 --ozet "+HEX, "approve"), ("dosya liste", "files"),
                 ("oto durum", "auto.status"), ("ayar goster", "config"),
                 ("taslak arac saat --parametre {}", "draft.call")]
        for command, op in cases:
            with self.subTest(command=command):
                self.assertEqual(await self.command(*command.split(), "--json"), 0, self.out)
                self.assertEqual(json.loads(self.out), dict(v=1, ok=True, data=dict(self.result, kod=ID[:6])))
                self.assertEqual(self.calls[-1][0], op)
                self.assertFalse(self.err)

    async def test_stdin(self):
        raw = "satır\r\nö\n".encode()
        self.assertEqual(await self.command("--json", "taslak", "mesaj", "--baslik", "a",
                                           "--stdin", "--otomatik", stdin=raw), 0)
        self.assertEqual(self.calls[-1][1]["metin"], raw.decode())
        self.assertTrue(self.calls[-1][1]["otomatik"])
        self.assertEqual(await self.command("taslak", "mesaj", "--baslik", "a",
                                           "--stdin", stdin=b"\xff"), 2)

    async def test_telegram_stdin_only(self):
        cmd = ["telegram-yanit", "--kimden", "sahip", "--n"]
        for suffix in (["1"], ["1", "--metin", "mesaj"], ["0", "--stdin"],
                       [ID, "--stdin"]):
            self.assertEqual(await self.command(*cmd, *suffix, stdin=b"metin"), 2)
        self.assertEqual(await self.command(*cmd, "1", "--stdin", stdin=b"\xff"), 2)
        self.assertEqual(await self.command(*cmd, "1", "--stdin", stdin=b"x"*65537), 8)
        self.assertFalse(self.calls)

    async def test_code_errors(self):
        cmd = ["--json", "telegram-yanit", "--kimden", "sahip", "--stdin"]
        for options in ([], ["--kod", "abc"], ["--kod", "zz1234"],
                        ["--kod", "000000", "--n", "1"]):
            self.assertEqual(await self.command(*cmd, *options, stdin=b"x"), 2)
        self.assertFalse(self.calls)
        self.result = dict(items=[dict(n=1, id=ID, type="msg"),
                                  dict(n=2, id=OTHER_ID, type="msg")], next=None)
        for code, status, error in (("abcdef", 4, "not_found"), ("000000", 5, "conflict")):
            self.assertEqual(await self.command(*cmd, "--kod", code, stdin=b"x"), status)
            self.assertEqual(json.loads(self.out)["error"], dict(code=error, field="kod"))
        self.assertEqual([op for op, _ in self.calls], ["read", "read"])

    async def test_code_collision_across_pages(self):
        pages = [dict(items=[dict(n=1, id=ID, type="msg")], next=1),
                 dict(items=[dict(n=2, id=OTHER_ID, type="file.offer")], next=None)]
        with patch.object(cli.ipc, "call", side_effect=pages) as call:
            with self.assertRaises(cli.Fault) as raised:
                await cli._number_for_code("000000")
        self.assertEqual(raised.exception.code, "conflict")
        self.assertEqual([c.args[1]["sonra"] for c in call.await_args_list], [0, 1])

    async def test_list_code(self):
        item = dict(n=1, id=ID, type="file.offer", dir="in")
        self.result = dict(items=[item], next=None)
        for cmd in (["oku", "--isaretleme"], ["dosya", "liste"]):
            self.assertEqual(await self.command(*cmd, "--json"), 0)
            self.assertEqual(json.loads(self.out)["data"]["items"], [dict(item, kod=ID[:6])])
            self.assertEqual(await self.command(*cmd), 0)
            self.assertIn("items[0].kod", self.out)
            self.assertIn(ID[:6], self.out)

    async def test_mark(self):
        self.result = dict(items=[dict(n=3, version=5, dir="in"),
                                  dict(n=7, version=8, dir="out")], next=None)
        self.assertEqual(await self.command("--json", "oku"), 0)
        self.assertEqual(self.calls[-1], ("mark", {"items": [{"n": 3, "version": 5}]}))
        self.assertEqual(await self.command("oku", "--isaretleme"), 0)
        self.assertEqual(self.calls[-1][0], "read")

    async def test_invalid(self):
        for command in ("onizle 0", "onizle d53", "oku --adet 101", "x",
                        "taslak arac saat --parametre []", "dinle --bekle 86401"):
            self.assertEqual(await self.command("--json", *command.split()), 2)
            self.assertFalse(json.loads(self.out)["ok"])
            self.assertFalse(self.err)
        self.assertFalse(self.calls)

    async def test_exits(self):
        for n, code in enumerate(("internal", "schema", "policy", "unknown_ref", "conflict",
                                  "busy", "hash_mismatch", "storage"), start=1):
            self.failure = code
            self.assertEqual(await self.command("--json", "durum"), n)
            self.assertEqual(json.loads(self.out)["error"], dict(code=code, field=None))
            self.assertFalse(self.err)
        self.assertEqual(await self.command("durum"), 8)
        self.assertFalse(self.out)
        self.assertIn("storage", self.err)

    async def test_files(self):
        path = self.root / "x"
        path.write_bytes(b"test")
        self.assertEqual(await self.command("taslak", "dosya", str(path)), 0)
        self.assertEqual(self.calls[-1][1], dict(name="x", size=4, kod=False, konu=None, otomatik=False))
        self.assertEqual(await self.command("dosya", "al", "1", str(path)), 5)
        dest = self.root / "y"
        self.bad_hash = True
        self.assertEqual(await self.command("dosya", "al", "1", str(dest)), 7)
        self.assertFalse(dest.exists())
        self.bad_hash = False
        self.assertEqual(await self.command("dosya", "al", "1", str(dest)), 0)
        self.assertEqual(dest.read_bytes(), b"test")
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)

    async def test_f1_publish_verified_inode(self):
        path = self.root / "out"
        with cli._publish(path) as target:
            target.write(b"verified")
            for tmp in self.root.glob(".kovan-*"):
                if tmp.is_file():
                    tmp.rename(self.root / "original")
                    tmp.symlink_to("elsewhere")
        self.assertFalse(path.is_symlink())
        self.assertEqual(path.read_bytes(), b"verified")

    async def test_f1_upload_refuses_parent_symlink(self):
        (self.root / "real").mkdir()
        (self.root / "real/data").write_bytes(b"test")
        (self.root / "link").symlink_to("real")
        self.assertEqual(await self.command("taslak", "dosya", str(self.root/"link/data")), 8)
        self.assertFalse(self.calls)

    async def test_unsafe_file(self):
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        link = self.root / "link"
        link.symlink_to(self.root)
        for path in (link, fifo):
            self.assertEqual(await self.command("taslak", "dosya", str(path)), 8)
        self.assertEqual(await self.command("dosya", "al", "1", str(link/"z")), 8)
        self.assertEqual(await self.command("dosya", "al", "1", "/tmp/../z"), 2)
        self.assertFalse(self.calls)

    async def test_watch(self):
        self.assertEqual(await self.command("dinle", "--bir", "--json"), 0)
        self.assertEqual(json.loads(self.out)["data"]["cursor"], 8)

    async def test_usage(self):
        for flag in ("--help", "--version"):
            self.assertEqual(await self.command(flag), 0)
            self.assertIn("kovan", self.out)
        self.assertFalse(self.calls)


class Admin(unittest.TestCase):
    def test_offline_keys_and_stream(self):
        from kovan import kripto
        from kovan.sozlesme import Fault
        from tests.destek import identities, temp_root
        with temp_root() as root:
            local = cli._offline(root, "generate", {"yenile": False})
            self.assertEqual(local, cli._offline(root, "public", {}))
            self.assertNotIn("ed_seed", local)
            with self.assertRaises(Fault):
                cli._offline(root, "generate", {"yenile": False})
            peer = kripto.public(identities()[1])
            pair = dict(s=kripto.stream_id(local["kid"], peer["kid"]),
                        kid=peer["kid"], mode="server", yenile=False)
            for _ in range(2):
                cli._offline(root, "retire", pair)
                cli._offline(root, "activate", pair)
                cli._offline(root, "check", pair)
            renewed = cli._offline(root, "generate", {"yenile": True})
            for key in ("x_public", "ed_public"):
                self.assertNotEqual(renewed[key], local[key])
            with self.assertRaises(Fault):
                cli._offline(root, "retire", pair)

    def test_root_required(self):
        with patch.object(os, "geteuid", return_value=123), redirect_stdout(io.StringIO()):
            for cmd in ("oto ac", "oto kapat", "anahtar uret", "ayar dogrula --dosya x"):
                self.assertEqual(cli.main(["--json", *cmd.split()]), 3)
