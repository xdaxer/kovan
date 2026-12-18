"""Yerel ayar anlık görüntüsü, Linux soket ve hesap denetimleri."""

import asyncio
import grp
import hashlib
import inspect
import os
import pwd
import re
import signal
import socket
import stat
import struct
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from . import kripto
from .protokol import canonical, decode, unb64
from .sozlesme import AUTH, POLICY, SCHEMA, Config, Fault, Obj, Peer, Remote
from kovan.sozlesme import SERVICE_USER


class System:
    """Testlerde bu sınırın yerine yerel bir hesap tablosu takılabilir."""

    strict = True
    by_name = staticmethod(pwd.getpwnam)
    by_uid = staticmethod(pwd.getpwuid)
    groups = staticmethod(os.getgrouplist)

    @staticmethod
    def gid(name):
        return grp.getgrnam(name).gr_gid


SYSTEM = System()
_KEYS = ("ed_public", "x_public", "ed_fp", "x_fp")


def _check(ok, field, code=SCHEMA):
    if not ok:
        raise Fault(code, field)


MAX_EXCLUDED = 4096


def valid_excluded(item) -> bool:
    """Kasaya göre göreli, normalleştirilmiş bir yol: mutlak değil, '..' ve '.' parçası yok."""
    return (type(item) is str and 0 < len(item) <= 1024 and item.isprintable()
            and "\\" not in item and not item.startswith("/") and not item.endswith("/")
            and all(p not in ("", ".", "..") for p in item.split("/")))


def _fields(value, names, field, optional=""):
    required = set(names.split())
    _check(type(value) is dict and required <= value.keys() <= required | set(optional.split()),
           field)


_EXPIRY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
SCOPES = ("hepsi", "konular")


def expiry_ms(value: str) -> int:
    """`YYYY-MM-DDTHH:MM:SSZ` UTC değeri. 3.10'da fromisoformat Z kabul etmez."""
    _check(type(value) is str and _EXPIRY.fullmatch(value), "otomatik.bitis")
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise Fault(SCHEMA, "otomatik.bitis") from None
    return int(moment.timestamp()) * 1000


def automation(raw: Obj) -> Obj:
    """Doğrulanmış otomatik ayarını isteğe bağlı alanların varsayılanlarıyla döndür."""
    auto = raw["otomatik"]
    return dict(kapsam=auto.get("kapsam", "hepsi"), konular=list(auto.get("konular", [])),
                bitis=auto.get("bitis"), konu_token_butcesi=auto.get("konu_token_butcesi", 0))


def _scope(auto):
    _check(auto.get("kapsam", "hepsi") in SCOPES, "otomatik.kapsam")
    if "konu_token_butcesi" in auto:
        _range(auto["konu_token_butcesi"], 0, 10**10, "otomatik.konu_token_butcesi")
    if "bitis" in auto:
        expiry_ms(auto["bitis"])
    if auto.get("kapsam", "hepsi") != "konular":
        _check("konular" not in auto, "otomatik.konular")
        return
    # Sınırlı tartışma: otomasyonun daraltılmış biçimi, ikinci bir yol değil.
    threads = auto.get("konular")
    _check(type(threads) is list and 1 <= len(threads) <= 100
           and all(type(t) is str and _UUID4.fullmatch(t) for t in threads)
           and len(set(threads)) == len(threads), "otomatik.konular")
    _check("bitis" in auto, "otomatik.bitis")
    _check(auto["konu_tur_siniri"] > 0, "otomatik.konu_tur_siniri")
    perms = auto["izinler"]
    _check(perms["mesaj"] and not any(v for k, v in perms.items() if k != "mesaj"),
           "otomatik.izinler")


def _range(value, low, high, field):
    _check(type(value) is int and low <= value <= high, field)


def check_path(path: Path, *, program=False, trusted=True):
    """Dizin zincirini symlink izlemeden denetle."""
    _check(path.is_absolute() and '..' not in path.parts, "path", POLICY)
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if program and part == path:
            _check(stat.S_ISREG(info.st_mode) and os.access(part, os.X_OK), "argv", POLICY)
        else:
            _check(stat.S_ISDIR(info.st_mode), "path", POLICY)
        if trusted and SYSTEM.strict:
            _check(info.st_uid == 0 and not info.st_mode & 0o022, "path", POLICY)


def read_json(path: Path, kind: str) -> Obj:
    """Boyut, tür ve sahiplik açık fd üzerinde denetlenir."""
    limit = 262144 if kind == "araclar" else 65536
    secret = kind == "telegram"
    try:
        check_path(path.parent)
        if SYSTEM.strict:
            parent = path.parent.lstat()
            _check(parent.st_gid == 0 and stat.S_IMODE(parent.st_mode) == 0o755, kind, POLICY)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, kind, POLICY)
            _check(stat.S_IMODE(info.st_mode) == (0o600 if secret else 0o640), kind, POLICY)
            if SYSTEM.strict:
                uid = SYSTEM.by_name(SERVICE_USER).pw_uid if secret else 0
                group = "kovan-katalog" if kind == "araclar" else SERVICE_USER
                _check((info.st_uid, info.st_gid) == (uid, SYSTEM.gid(group)), kind, POLICY)
            with open(fd, "rb", closefd=False) as source:
                data = source.read(limit + 1)
            return decode(data, limit, strict=False)
        finally:
            os.close(fd)
    except Fault as exc:
        raise Fault(exc.code, kind) from None
    except (OSError, KeyError, ValueError):
        raise Fault(POLICY, kind) from None


def _roles(raw):
    local = raw["yerel"]
    _fields(local, "ajan sahip kosucu", "yerel")
    mode = raw["onay_kipi"]
    _check(mode in ("ayni-hesap", "sahip-hesabi"), "onay_kipi")
    ids = {}
    try:
        forbidden = {0, SYSTEM.by_name(SERVICE_USER).pw_uid, SYSTEM.by_name("kovan-arac").pw_uid}
        for role, name in local.items():
            _check(type(name) is str and name and "\0" not in name, "yerel." + role)
            user = SYSTEM.by_name(name)
            _check(user.pw_uid not in forbidden and user.pw_name == name, "yerel." + role, AUTH)
            ids[role] = user.pw_uid
    except (KeyError, OSError, ValueError, OverflowError):
        raise Fault(AUTH, "yerel") from None
    if mode == "ayni-hesap":
        _check(ids["sahip"] == ids["ajan"], "onay_kipi", POLICY)
    else:
        _check(ids["sahip"] not in (ids["ajan"], ids["kosucu"]), "onay_kipi", POLICY)
    return ids


def remote(es: Obj) -> Remote | None:
    keys = {key: es[key] for key in _KEYS}
    if all(value == "" for value in keys.values()):
        return None
    try:
        kid = kripto.kid(unb64(keys["ed_public"], 32), unb64(keys["x_public"], 32))
        return kripto.pin(dict(keys, v=1, kid=kid), keys["ed_fp"], keys["x_fp"])
    except Fault as exc:
        raise Fault(exc.code, "es") from None


def _url(value):
    _check(type(value) is str and value.isprintable() and
           not re.search(r"[\s@?#\\%]", value), "es.url")
    try:
        url = urlsplit(value)
        host = url.hostname
        _check(url.scheme == "wss" and host and url.path == "/ws" and
               not url.netloc.endswith(":") and url.port != 0, "es.url")
        if ":" in host:
            _check(re.fullmatch(r"\[[0-9A-Fa-f:.]+\](?::[0-9]+)?", url.netloc), "es.url")
        else:
            labels = host.removesuffix(".").encode("idna").decode().split(".")
            _check(all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?", part)
                       for part in labels), "es.url")
    except ValueError:
        raise Fault(SCHEMA, "es.url") from None


def _validate(raw, *, check_vault=True):
    _fields(raw, "surum ad dinle es yerel onay_kipi otomatik dosya telegram", "ayarlar")
    _range(raw["surum"], 1, 1, "surum")
    listen, es = raw["dinle"], raw["es"]
    _fields(listen, "adres port yol", "dinle")
    _check(listen["adres"] == "127.0.0.1", "dinle.adres")
    _range(listen["port"], 1024, 65535, "dinle.port")
    _check(listen["yol"] == "/ws", "dinle.yol")
    _fields(es, "ad url ed_public x_public ed_fp x_fp", "es")
    for field, name in (("ad", raw["ad"]), ("es.ad", es["ad"])):
        _check(type(name) is str and len(name.encode()) <= 64 and name.isprintable()
               and any(unicodedata.category(c)[0] in "LNPS" for c in name), field)
    _check(raw["ad"] != es["ad"], "es.ad")
    _url(es["url"])
    peer = remote(es)
    _roles(raw)

    auto, files, telegram = raw["otomatik"], raw["dosya"], raw["telegram"]
    _fields(auto, "acik gunluk_sinir konu_tur_siniri model kasa izinler", "otomatik",
            "kasa_haric kapsam konular bitis konu_token_butcesi")
    _check(type(auto["acik"]) is bool, "otomatik.acik")
    _check(peer is not None or not auto["acik"], "otomatik.acik", POLICY)
    _range(auto["gunluk_sinir"], 1, 100000, "otomatik.gunluk_sinir")
    _range(auto["konu_tur_siniri"], 0, 1000, "otomatik.konu_tur_siniri")
    _check(type(auto["model"]) is str and
           re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", auto["model"]), "otomatik.model")
    perms = auto["izinler"]
    _fields(perms, "mesaj arac_cagir arac_sun dosya kod", "otomatik.izinler")
    for key, value in perms.items():
        _check(type(value) is bool, "otomatik.izinler." + key)
    _scope(auto)
    vault = auto["kasa"]
    if vault is not None:
        _check(type(vault) is str and vault.startswith("/") and not vault.startswith("//")
               and "\0" not in vault and ".." not in Path(vault).parts
               and Path(vault) != Path("/"), "otomatik.kasa")
        if check_vault:
            try:
                check_path(Path(vault), trusted=False)
            except (OSError, ValueError, Fault):
                raise Fault(POLICY, "otomatik.kasa") from None

    excluded = auto.get("kasa_haric", [])
    _check(type(excluded) is list and len(excluded) <= MAX_EXCLUDED
           and (vault is not None or not excluded), "otomatik.kasa_haric")
    for item in excluded:
        _check(valid_excluded(item), "otomatik.kasa_haric")

    _fields(files, "azami_mib parca_kib bosluk_mib", "dosya", "saklama_gun gonderilen_sil")
    _range(files["azami_mib"], 1, 4096, "dosya.azami_mib")
    if "saklama_gun" in files:
        # 0 kapalı. Otomatik saklama temizliği yalnız açık sahip ayarıyla çalışır.
        _range(files["saklama_gun"], 0, 3650, "dosya.saklama_gun")
    if "gonderilen_sil" in files:
        _check(type(files["gonderilen_sil"]) is bool, "dosya.gonderilen_sil")
    _range(files["bosluk_mib"], 64, 65536, "dosya.bosluk_mib")
    _check(type(files["parca_kib"]) is int and files["parca_kib"] in (64, 128, 256, 512, 1024),
           "dosya.parca_kib")
    _fields(telegram, "acik icerik es_aktarim", "telegram")
    for name, value in telegram.items():
        _check(type(value) is bool, "telegram." + name)


@dataclass(frozen=True)
class _TelegramConfig(Config):
    # Sır dosyasından yalnız bu bilgi kalır. raw ve politika özeti değişmez.
    has_peer_chat: bool


def has_peer_chat(cfg: Config | None) -> bool:
    return isinstance(cfg, _TelegramConfig) and cfg.has_peer_chat


def _secret(path):
    doc = read_json(path, "telegram")
    _check(doc.keys() in ({"bot_token", "chat_id"}, {"bot_token", "chat_id", "es_chat_id"}),
           "telegram")
    _check(type(doc["bot_token"]) is str and re.fullmatch(r"[A-Za-z0-9:_-]{1,256}", doc["bot_token"]),
           "telegram.bot_token")
    for key in ("chat_id", "es_chat_id"):
        if key in doc:
            _check(type(doc[key]) is str and re.fullmatch(r"-?[1-9][0-9]*", doc[key]),
                   "telegram." + key)
    return doc


def load(root: Path) -> Config:
    return _load(root, check_vault=True)


def service_config(root: Path) -> Config:
    # ProtectHome altında kasa görünmez. Koşucu gerçek yolu ayrıca sınar.
    return _load(root, check_vault=False)


def _load(root, *, check_vault):
    from .araclar import read_catalog

    directory = root / "etc/kovan"
    before = _stamp(directory)
    raw = read_json(directory / "ayarlar.json", "ayarlar")
    _validate(raw, check_vault=check_vault)
    read_catalog(directory / "araclar.json", raw["otomatik"]["kasa"])
    rev = hashlib.sha256(canonical(raw)).hexdigest()
    if raw["telegram"]["acik"]:
        cfg = _TelegramConfig(raw, rev, "es_chat_id" in _secret(directory / "telegram.json"))
    else:
        cfg = Config(raw, rev)
    _check(before == _stamp(directory), "ayarlar", POLICY)
    return cfg


def _stamp(directory):
    values = []
    for name in (".", "ayarlar.json", "araclar.json", "telegram.json"):
        try:
            info = (directory / name).lstat()
            values.append((info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        except OSError:
            values.append(None)
    return values


_watchers = set()


def _reload():
    for event in _watchers:
        event.set()


async def watch(root: Path, apply: Callable) -> None:
    """Başlangıçta ve değişimde apply(Config), güvenli durumda apply(Fault).

    Denetim sırasında olay döngüsüne dönülmez. apply yeni durumu ilk
    await'ten önce yayımlar. Kabul edilen eş hizmet ömrü boyunca sabittir.
    """
    loop = asyncio.get_running_loop()
    hup = asyncio.Event()
    if not _watchers:
        loop.add_signal_handler(signal.SIGHUP, _reload)
    _watchers.add(hup)
    previous = pinned = None
    directory = root / "etc/kovan"
    try:
        while True:
            stamp = _stamp(directory)
            if hup.is_set() or stamp != previous:
                if hup.is_set() and hasattr(apply, "on_hup"):
                    apply.on_hup()
                hup.clear()
                try:
                    cfg = service_config(root)
                    identity = tuple(cfg.raw["es"][key] for key in _KEYS)
                    _check(pinned is None or pinned == identity, "es", AUTH)
                    _check(stamp == _stamp(directory), "ayarlar", POLICY)
                    state = cfg
                    previous = stamp
                except Fault as exc:
                    state = Fault(exc.code, exc.field)
                    previous = None
                result = apply(state)
                if inspect.isawaitable(result):
                    result = await result
                # Daemon DB akışını da doğrulamadan hatalı adayı sabitleme.
                if result is False:
                    previous = None
                elif isinstance(state, Config):
                    pinned = identity
            try:
                await asyncio.wait_for(hup.wait(), 2)
            except asyncio.TimeoutError:
                pass
    finally:
        _watchers.discard(hup)
        if not _watchers:
            loop.remove_signal_handler(signal.SIGHUP)


def peercred(sock: socket.socket) -> Peer:
    try:
        creds = struct.Struct("iII")
        pid, uid, gid = creds.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, creds.size))
        _check(sock.family == socket.AF_UNIX and pid > 0, "peer", AUTH)
        return Peer(uid, gid, pid)
    except (OSError, struct.error):
        raise Fault(AUTH, "peer") from None


def check_socket(path: Path, group: str) -> None:
    try:
        check_path(path.parent)
        info = path.lstat()
        _check(stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660, "socket", AUTH)
        if SYSTEM.strict:
            _check(info.st_uid == 0 and info.st_gid == SYSTEM.gid(group), "socket", AUTH)
    except (OSError, KeyError):
        raise Fault(AUTH, "socket") from None


def activation(path: Path, group: str, fd: int = 3) -> socket.socket:
    _check(fd == 3 and os.environ.get("LISTEN_PID") == str(os.getpid())
           and os.environ.get("LISTEN_FDS") == "1", "fd", AUTH)
    check_socket(path, group)
    try:
        sock = socket.socket(fileno=fd)
        try:
            _check(sock.family == socket.AF_UNIX and sock.type == socket.SOCK_STREAM
                   and sock.getsockname() == str(path)
                   and sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN), "fd", AUTH)
            sock.set_inheritable(False)
            sock.setblocking(False)
            return sock
        except BaseException:
            sock.close()
            raise
    except OSError:
        raise Fault(AUTH, "fd") from None


def check_server(sock: socket.socket, name: str = SERVICE_USER) -> None:
    """Bağlanılan soketin karşısında beklenen hizmet olmalı.

    systemd soket etkinleştirmesinde SO_PEERCRED bazı çekirdeklerde listen()
    yapan PID 1'i (root), bazılarında accept() eden hizmet sürecini verir.
    İkisi de kabul edilir; başka her kimlik reddedilir.
    """
    peer = peercred(sock)
    if peer == Peer(0, 0, 1):
        return
    try:
        user = SYSTEM.by_name(name)
    except (KeyError, OSError):
        raise Fault(AUTH, "peer") from None
    _check(peer.uid != 0 and (peer.uid, peer.gid) == (user.pw_uid, user.pw_gid), "peer", AUTH)


def check_service(peer: Peer, name: str) -> None:
    try:
        user = SYSTEM.by_name(name)
        _check(peer.uid != 0 and (peer.uid, peer.gid) == (user.pw_uid, user.pw_gid),
               "peer", AUTH)
    except (KeyError, OSError):
        raise Fault(AUTH, "peer") from None


def authorize(peer: Peer, op: str, cfg: Config) -> None:
    """Gelen çağrı önizleme/iptalinde dispatch ayrıca approve yetkisini sınar."""
    if op == "admin.rev":
        _check(peer.uid == peer.gid == 0, "peer", AUTH)
        return
    raw = cfg.raw
    if not raw:
        raise Fault(POLICY, "ayarlar")
    roles = _roles(raw)
    try:
        user = SYSTEM.by_uid(peer.uid)
        groups = SYSTEM.groups(user.pw_name, user.pw_gid)
        _check(user.pw_uid == peer.uid and peer.gid in groups
               and SYSTEM.gid("kovan-istemci") in groups, "peer", AUTH)
        active = {role for role, uid in roles.items()
                  if uid == peer.uid and raw["yerel"][role] == user.pw_name}
        if active and op in ("status", "auto.status", "tools", "watch"):
            return
        if "kosucu" in active and op in ("job.take", "job.finish", "job.fail"):
            return
        if active & {"ajan", "sahip"} and op in (
            "read", "mark", "draft.msg", "draft.call", "draft.file", "preview",
            "cancel", "files", "config", "validate", "public",
            # v1.1 salt okunur görünümler. Okundu işareti ve yetki vermezler.
            "threads", "agenda", "trace", "permissions", "decisions", "purge.preview",
        ):
            return
        if "sahip" in active and op in ("approve", "fetch", "purge", "auto.resume", "telegram.reply",
                                        "export", "decision.set", "auto.unhalt"):
            if raw["onay_kipi"] == "ayni-hesap" or SYSTEM.gid("kovan-sahip") in groups:
                return
    except (KeyError, OSError, ValueError, OverflowError):
        raise Fault(AUTH, "peer") from None
    raise Fault(AUTH, "op")


def authorize_auto(peer: Peer, op: str, cfg: Config) -> None:
    """Sadece --otomatik isteyen taslaklar için ek UID denetimi."""
    authorize(peer, op, cfg)
    _check(op in ("draft.msg", "draft.call", "draft.file")
           and peer.uid == _roles(cfg.raw)["ajan"], "peer", AUTH)
