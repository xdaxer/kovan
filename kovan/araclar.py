"""Yerel katalog ve iki uçta ortak olan kapalı argüman denetimi."""

import hashlib
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import ayar, protokol
from .protokol import canonical, validate_data
from .sozlesme import POLICY, SCHEMA, STALE_CATALOG, Fault, Obj

_PUBLIC = ("name", "description", "schema", "otomatik_izinli")
_PRIVATE = ("argv", "cwd", "timeout_s", "max_output")
_FORBIDDEN = frozenset("""
sh bash dash zsh fish ksh csh tcsh busybox env sudo su doas node nodejs deno bun
tclsh awk gawk mawk sed find xargs ssh scp rsync curl wget nc ncat socat git tar zip
unzip cat less more head tail cp mv rm dd tee docker podman systemctl journalctl
crontab claude codex grok
""".split())
_PREFIXES = ("python", "perl", "ruby", "php", "lua")
_DEFAULT_VAULT = "/home/daxer/Documents/ventaOS"
_SLOT = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")


@dataclass(frozen=True)
class Catalog:
    rev: str
    public: list[Obj]
    private: dict[str, Obj] = field(repr=False)


@dataclass(frozen=True)
class Plan:
    argv: list[str] = field(repr=False)
    cwd: str
    timeout_s: int
    max_output: int


def _require(ok, field):
    if not ok:
        raise Fault(SCHEMA, field)


def validate_args(schema: Obj, args: Obj) -> None:
    # İlan gelmeden de çağrılabilir. L1 ile aynı şema ve JSON profili.
    canonical(schema)
    protokol._schema(schema)
    props = schema["properties"]
    _require(type(args) is dict and args.keys() == props.keys(), "args")
    for name, spec in props.items():
        value = args[name]
        if spec["type"] == "string":
            ok = type(value) is str and value in spec["enum"]
        elif spec["type"] == "integer":
            ok = type(value) is int and spec["minimum"] <= value <= spec["maximum"]
        else:
            ok = type(value) is bool
        _require(ok, "args." + name)


def _safe_value(value, cwd, forbidden):
    # Sabit --option=... ve çalışma dizinine göre verilen yolları da sınar.
    for part in (value, value.partition("=")[2]):
        if not part:
            continue
        path = Path(cwd) / part
        if ".." in path.parts or any(prefix in str(path) for prefix in forbidden):
            raise Fault(POLICY, "araclar.argv")


def data_file(arg, cwd):
    """Sabit YOL veya --seçenek=YOL. Yalnız / içeren açık yollar okuma izni verir."""
    value = arg.partition("=")[2] if arg.startswith("-") and "=" in arg else arg
    if not value or value == "/" or "\n" in value:
        # df / yalnız dosya sistemi istatistiği ister, köke okuma izni verilmez.
        return None
    path = Path(cwd) / value
    try:
        ayar.check_path(path.parent)
        info = path.lstat()
    except FileNotFoundError:
        if "/" not in value:
            return None
        raise Fault(POLICY, "araclar.path") from None
    except (OSError, ValueError, Fault):
        raise Fault(POLICY, "araclar.path") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or ayar.SYSTEM.strict and (info.st_uid != 0 or info.st_mode & 0o022)):
        raise Fault(POLICY, "araclar.path")
    return str(path) if "/" in value else None


def _private(tool, vault):
    argv, cwd = tool["argv"], tool["cwd"]
    _require(type(argv) is list and 1 <= len(argv) <= 32, "araclar.argv")
    _require(type(cwd) is str and "\0" not in cwd and Path(cwd).is_absolute(), "araclar.cwd")
    forbidden = ["/var/lib/kovan", "/etc/kovan", _DEFAULT_VAULT,
                 "/.ssh", "/.claude", "/.codex", "/.config"]
    if vault:
        forbidden.append(str(Path(vault)))
    _safe_value(cwd, cwd, forbidden)
    slots = []
    for index, arg in enumerate(argv):
        _require(type(arg) is str and "\0" not in arg and len(arg.encode()) <= 512, "araclar.argv")
        match = _SLOT.fullmatch(arg)
        if match:
            slots.append(match[1])
        else:
            _require("{" not in arg and "}" not in arg, "araclar.argv")
            _safe_value(arg, cwd, forbidden)
            if index:
                data_file(arg, cwd)
    _require(sorted(slots) == sorted(tool["schema"]["properties"]), "araclar.argv")
    for spec in tool["schema"]["properties"].values():
        for value in spec.get("enum", ()):
            _safe_value(value, cwd, forbidden)
    program = Path(argv[0])
    _require(program.is_absolute(), "araclar.argv")
    if program.name in _FORBIDDEN or program.name.startswith(_PREFIXES):
        raise Fault(POLICY, "araclar.argv")
    for key, low, high in (("timeout_s", 1, 60), ("max_output", 256, 32768)):
        _require(type(tool[key]) is int and low <= tool[key] <= high, "araclar." + key)
    try:
        ayar.check_path(program, program=True)
        ayar.check_path(Path(cwd))
    except (OSError, ValueError, Fault):
        raise Fault(POLICY, "araclar.path") from None


def read_catalog(path: Path, vault: str | None = None) -> Catalog:
    raw = ayar.read_json(path, "araclar")
    _require(raw.keys() == {"surum", "araclar"} and type(raw["surum"]) is int
             and raw["surum"] == 1 and type(raw["araclar"]) is list, "araclar")
    rev = hashlib.sha256(b"kovan/v1/catalog\0" + canonical(raw)).hexdigest()
    public = []
    for tool in raw["araclar"]:
        _require(type(tool) is dict and tool.keys() == set(_PUBLIC + _PRIVATE), "araclar")
        _require(type(tool["name"]) is str, "araclar.name")
        public.append({k: tool[k] for k in _PUBLIC})
    public.sort(key=lambda item: item["name"])
    try:
        validate_data("tool.list", {"rev": rev, "tools": public})
    except Fault as exc:
        raise Fault(exc.code, "araclar") from None
    for tool in raw["araclar"]:
        _private(tool, vault)
    return Catalog(rev, public, {tool["name"]: tool for tool in raw["araclar"]})


def catalog(path: Path) -> Catalog:
    settings = path.with_name("ayarlar.json")
    try:
        settings.lstat()
    except FileNotFoundError:
        return read_catalog(path)
    except OSError:
        raise Fault(POLICY, "ayarlar") from None
    raw = ayar.read_json(settings, "ayarlar")
    auto = raw.get("otomatik")
    _require(type(auto) is dict and "kasa" in auto and
             (auto["kasa"] is None or type(auto["kasa"]) is str), "otomatik.kasa")
    return read_catalog(path, auto["kasa"])


def plan(cat: Catalog, call: Obj) -> Plan:
    _require(type(call) is dict and call.keys() in (
        {"rev", "name", "args"}, {"rev", "name", "args", "thread"},
        {"rev", "name", "args", "call_id"}), "call")
    if call["rev"] != cat.rev:
        raise Fault(STALE_CATALOG, "rev")
    _require(type(call["name"]) is str and call["name"] in cat.private, "name")
    tool = cat.private[call["name"]]
    args = call["args"]
    validate_args(tool["schema"], args)
    argv = []
    for arg in tool["argv"]:
        match = _SLOT.fullmatch(arg)
        if match:
            value = args[match[1]]
            arg = value if type(value) is str else canonical(value).decode("ascii")
        argv.append(arg)
    return Plan(argv, tool["cwd"], tool["timeout_s"], tool["max_output"])
