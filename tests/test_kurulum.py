"""Kurulu sistem veya paket oluşturma aracı gerektirmeyen dağıtım denetimleri."""

import importlib
import json
import re
import unittest
from pathlib import Path

from kovan import ipc, isci, oto

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
UNITS = DEPLOY / "systemd"


def section(name):
    # Bu projenin tek satırlık JSON uyumlu TOML değerleri.
    data = {}
    active = False
    for line in (ROOT / "pyproject.toml").read_text().splitlines():
        line = line.strip()
        if line.startswith("["):
            active = line == "[" + name + "]"
        elif active and line and not line.startswith("#"):
            key, value = line.split("=", 1)
            data[key.strip()] = json.loads(value)
    return data


class Installation(unittest.TestCase):
    def test_package(self):
        project = section("project")
        self.assertEqual(project["name"], "kovan")
        self.assertEqual(project["requires-python"], ">=3.10")
        self.assertEqual(set(project["dependencies"]), {"websockets>=16,<17", "cryptography>=46,<52"})
        self.assertIn("kovan", section("tool.setuptools")["packages"])
        self.assertIn("sema.sql", section("tool.setuptools.package-data")["kovan"])
        self.assertIn("PRAGMA user_version=1", (ROOT / "kovan/sema.sql").read_text())
        scripts = section("project.scripts")
        self.assertEqual(scripts, {"kovan": "kovan.cli:main", "kovand": "kovan.daemon:main",
                                   "kovan-arac": "kovan.isci:main", "kovan-oto": "kovan.oto:main"})
        for entry in scripts.values():
            module, fn = entry.split(":")
            self.assertTrue(callable(getattr(importlib.import_module(module), fn)))

    def test_units(self):
        scripts = section("project.scripts")
        for name in ("kovand", "kovan-arac", "kovan-oto"):
            data = (UNITS / (name + ".service")).read_text()
            cmd, = re.findall(r"^ExecStart=/opt/kovan/venv/bin/(.+)$", data, re.M)
            self.assertIn(name, scripts)
            self.assertEqual(cmd, name + (" --mode server" if name == "kovand" else ""))
            self.assertIn("NoNewPrivileges=yes", data)
        self.assertIn("ProtectHome=yes", (UNITS / "kovand.service").read_text())
        self.assertIn("ExecStart=\nExecStart=/opt/kovan/venv/bin/kovand --mode client\n",
                      (UNITS / "client.conf").read_text())
        for name, path, group in (("kovand", ipc.SOCKET, "kovan-istemci"),
                                  ("kovan-arac", isci._SOCKET, "kovand")):
            unit = (UNITS / (name + ".socket")).read_text().splitlines()
            for prop in ("ListenStream=" + str(path), "SocketUser=root", "SocketGroup=" + group,
                         "SocketMode=0660", "Accept=no", "Service=" + name + ".service"):
                self.assertIn(prop, unit)

    def test_nginx_and_profiles(self):
        nginx = (DEPLOY / "nginx/kovan.conf").read_text()
        self.assertIn("location = /ws {", nginx)
        self.assertIn("proxy_pass http://127.0.0.1:8765;", nginx)
        self.assertIn("access_log off;", nginx)
        skill = (DEPLOY / "skills/kovan/SKILL.md").read_text()
        self.assertRegex(skill, r"\A---\nname: kovan\ndescription: [^\n]+\n---\n")
        self.assertIn("onay", (DEPLOY / "skills-local/kovan.md").read_text())
        self.assertIn("sor", (DEPLOY / "oto/system.txt").read_text())
        settings = json.loads((DEPLOY / "oto/settings.json").read_text())
        hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual(hook["command"], oto.HOOK + " --izin-denetle")
        self.assertEqual(hook["timeout"], 5)
        for name in ("kurulum-a", "kurulum-b", "kabul"):
            self.assertTrue((ROOT / ("docs/" + name + ".md")).is_file())
        b = (ROOT / "docs/kurulum-b.md").read_text()
        self.assertIn('"kasa": null', b)
        self.assertIn('"onay_kipi": "sahip-hesabi"', b)
