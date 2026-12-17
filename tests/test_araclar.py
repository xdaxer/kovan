import hashlib
import os
import unittest
from copy import deepcopy
from unittest.mock import patch

from kovan import ayar
from kovan.araclar import catalog, plan, validate_args
from kovan.protokol import canonical
from kovan.sozlesme import POLICY, STALE_CATALOG, Fault
from tests.destek import DATA, SCHEMA, TOOL, temp_root


def schema(**props):
    return dict(SCHEMA, properties=props, required=list(props))


TEXT = {"type": "string", "enum": ["+%H:%M", "+%H:%M:%S"]}
NUMBER = {"type": "integer", "minimum": 2, "maximum": 5}
BOOL = {"type": "boolean"}


class CatalogTest(unittest.TestCase):
    def setUp(self):
        context = temp_root()
        self.root = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        relaxed = patch.object(ayar.SYSTEM, "strict", False)
        relaxed.start()
        self.addCleanup(relaxed.stop)
        self.path = self.root / "etc/kovan/araclar.json"
        self.exe = self.root / "date"
        self.exe.touch(mode=0o755)
        self.tool = dict(deepcopy(TOOL), argv=[str(self.exe)], cwd=str(self.root),
                         timeout_s=3, max_output=1024)

    def write(self, doc):
        self.path.write_bytes(canonical(doc))
        self.path.chmod(0o640)
        return catalog(self.path)

    def load(self, **changes):
        return self.write({"surum": 1, "araclar": [dict(self.tool, **changes)]})

    def test_empty(self):
        cat = self.write({"surum": 1, "araclar": []})
        self.assertEqual((cat.public, cat.private), ([], {}))

    def test_public_and_private(self):
        other = dict(self.tool, name="disk-durumu")
        raw = {"surum": 1, "araclar": [self.tool, other]}
        cat = self.write(raw)
        self.assertEqual(cat.public, [dict(TOOL, name="disk-durumu"), TOOL])
        self.assertEqual(cat.rev, hashlib.sha256(b"kovan/v1/catalog\0"+canonical(raw)).hexdigest())
        other["timeout_s"] = 5
        new = self.write(raw)
        self.assertEqual(cat.public, new.public)
        self.assertNotEqual(cat.rev, new.rev)
        with self.assertRaises(Fault) as exc:
            plan(new, dict(DATA["tool.call"], rev=cat.rev))
        self.assertEqual(exc.exception.code, STALE_CATALOG)

    def test_catalog_limits(self):
        for doc in ({"surum": True, "araclar": []}, {"surum": 1, "araclar": {}},
                    {"surum": 1, "araclar": [], "more": 1},
                    {"surum": 1, "araclar": [self.tool, self.tool]},
                    {"surum": 1, "araclar": [dict(self.tool, name=f"a{i}") for i in range(33)]},
                    {"surum": 1, "araclar": [TOOL]}):
            with self.assertRaises(Fault):
                self.write(doc)
        for key, values in {
            "name": ["X", "a"*49], "description": ["", "ö"*257, "a\nb"],
            "otomatik_izinli": [1], "timeout_s": [0, 61, True], "max_output": [255, 32769, "256"],
            "cwd": [".", str(self.exe)], "extra": [1], "argv": [[], ["date"], [1],
                [str(self.exe)] + ["x"]*32, [str(self.exe), "ö"*257], [str(self.exe), "a\0b"]],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(Fault):
                    self.load(**{key: value})
        self.path.write_bytes(b" "*262144 + b"{}")
        with self.assertRaises(Fault):
            catalog(self.path)

    def test_forbidden_programs(self):
        names = """sh bash dash zsh fish ksh csh tcsh busybox env sudo su doas
            python python3.14 perl5 ruby3 node nodejs deno bun php8 lua5 tclsh awk
            gawk mawk sed find xargs ssh scp rsync curl wget nc ncat socat git tar zip
            unzip cat less more head tail cp mv rm dd tee docker podman systemctl journalctl
            crontab claude codex grok""".split()
        for name in names:
            path = self.root / name
            path.touch(mode=0o755)
            with self.subTest(name=name), self.assertRaises(Fault) as exc:
                self.load(argv=[str(path)])
            self.assertEqual(exc.exception.code, POLICY)

    def test_protected_paths(self):
        program = str(self.exe)
        vault = self.root / "kasa"
        vault.mkdir()
        for value in ("/var/lib/kovan/keys", "--conf=/etc/kovan/telegram.json",
                      "/etc//./kovan", "~/./.ssh/id", "~/.claude", "~/.codex/x",
                      "/home/owner/.config/secret", "/home/daxer/Documents/ventaOS/a",
                      "/var/local/../lib/kovan"):
            with self.subTest(value=value), self.assertRaises(Fault):
                self.load(argv=[program, value])
        settings = self.path.with_name("ayarlar.json")
        settings.write_bytes(canonical({"otomatik": {"kasa": str(vault)}}))
        settings.chmod(0o640)
        for changes in ({"cwd": str(vault)}, {"argv": [program, "--read="+str(vault/"x")]},
                        {"argv": [program, "--read=kasa/x"]}, {"argv": [program, ".ssh"]},
                        {"argv": [program, "{x}"], "schema": schema(x=dict(TEXT, enum=["kasa"]))}):
            with self.assertRaises(Fault):
                self.load(**changes)

    def test_f1_argument_symlink(self):
        (self.root/"alias").symlink_to(self.path.parent)
        (self.root/"file").symlink_to(self.path)
        for arg in ("file", "alias/araclar.json", "--read="+str(self.root/"file")):
            with self.subTest(arg=arg), self.assertRaisesRegex(Fault, "policy"):
                self.load(argv=[str(self.exe), arg])

    def test_symlink_and_modes(self):
        link = self.root / "link"
        link.symlink_to(self.root)
        for changes in ({"argv": [str(link/"date")]}, {"cwd": str(link)}):
            with self.assertRaises(Fault):
                self.load(**changes)
        os.chmod(self.exe, 0o644)
        with self.assertRaises(Fault):
            self.load()

    def test_schema(self):
        valid = schema(a=TEXT, b=BOOL)
        for invalid in (
            dict(valid, extra=None), dict(valid, additionalProperties=0), dict(valid, type="array"),
            dict(valid, required=["a", "a"]), dict(valid, required=["a"]),
            schema(**{f"a{i}": BOOL for i in range(17)}), schema(A=BOOL),
            schema(a=dict(BOOL, default=False)), schema(a={"type": "string"}),
            schema(a=dict(TEXT, pattern=".")), schema(a={"type": "array"}),
            schema(a=dict(NUMBER, minimum=True)), schema(a=dict(NUMBER, maximum=1)),
            schema(a=dict(NUMBER, maximum=2**31)), schema(a={"type": "integer"}),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(Fault) as exc:
                self.load(schema=invalid)
            self.assertEqual(exc.exception.field, "araclar")

    def test_reject_bad_enum(self):
        for values in ([], ["a", "a"], ["a"*257], [" "], ["-x"], ["a/b"], ["a\\b"],
                       ["x\x1b"], [True], [str(i) for i in range(33)]):
            with self.subTest(values=values), self.assertRaises(Fault):
                self.load(schema=schema(a=dict(TEXT, enum=values)), argv=[str(self.exe), "{a}"])

    def test_slots(self):
        for args in ([], ["{a}", "{a}"], ["{other}"], ["{a!r}"], ["--format={a}"],
                     ["{a:x}"], ["{a}", "}"], ["{{a}}"], ["{a[0]}"]):
            with self.subTest(args=args), self.assertRaises(Fault):
                self.load(schema=schema(a=TEXT), argv=[str(self.exe), *args])

    def test_plan_and_types(self):
        spec = schema(fmt=TEXT, n=NUMBER, enabled=BOOL)
        cat = self.load(schema=spec, argv=[str(self.exe), "-u", "{fmt}", "{enabled}", "{n}"])
        args = {"fmt": "+%H:%M", "enabled": True, "n": 2}
        for flag in (True, False):
            call = dict(DATA["tool.call"], rev=cat.rev, args=dict(args, enabled=flag))
            self.assertEqual(plan(cat, call).argv,
                             [str(self.exe), "-u", "+%H:%M", str(flag).lower(), "2"])
        validate_args(spec, dict(args, n=5))
        for invalid in ({}, dict(args, x=1), dict(args, enabled=1), dict(args, n=True),
                        dict(args, n=1), dict(args, n=6), dict(args, n="2"),
                        dict(args, fmt="-u"), dict(args, fmt="a/b"), dict(args, fmt="other")):
            with self.subTest(invalid=invalid), self.assertRaises(Fault):
                validate_args(spec, invalid)
