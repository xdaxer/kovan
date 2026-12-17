"""Kovan v1 kimlik, karşılıklı doğrulama ve imzalı zarf işlemleri."""

import hashlib
import secrets
import time

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .protokol import (
    CONTROL, MAX_BOX, MAX_CTR, MAX_PLAIN, b64, box_ciphertext, canonical, decode, unb64,
    validate, validate_body, validate_data,
)
from .sozlesme import (
    AUTH, CLOSED, INTERNAL, SCHEMA, TIMEOUT, TOO_LARGE, Fault, Identity, Obj, Raw,
    Record, Remote, Session,
)


def _domain(tag):
    return b"kovan/v1/" + tag.encode("ascii") + b"\0"


def _check(ok):
    if not ok:
        raise Fault(AUTH)


def _kid(ed, x):
    return hashlib.sha256(_domain("kid") + ed + x).hexdigest()


def stream_id(server_kid: str, client_kid: str) -> str:
    return hashlib.sha256(_domain("stream") + canonical([server_kid, client_kid])).hexdigest()


def _identity(ed, x):
    return Identity(_kid(ed.public_key().public_bytes_raw(),
                         x.public_key().public_bytes_raw()), ed, x)


def generate() -> Identity:
    return _identity(Ed25519PrivateKey.generate(), X25519PrivateKey.generate())


def identity_from_seeds(ed_seed: Raw, x_secret: Raw) -> Identity:
    _check(type(ed_seed) is bytes and len(ed_seed) == 32)
    _check(type(x_secret) is bytes and len(x_secret) == 32)
    return _identity(Ed25519PrivateKey.from_private_bytes(ed_seed),
                     X25519PrivateKey.from_private_bytes(x_secret))


def identity_bytes(me: Identity) -> Raw:
    """Yalnız yerel kimlik.json için özel anahtar belgesi."""
    return canonical({"v": 1, "ed_seed": b64(me.ed.private_bytes_raw()),
                      "x_secret": b64(me.x.private_bytes_raw())})


def identity_from_bytes(data: Raw) -> Identity:
    doc = decode(data, 65536, strict=False)
    _check(doc.keys() == {"v", "ed_seed", "x_secret"})
    _check(type(doc["v"]) is int and doc["v"] == 1)
    return identity_from_seeds(unb64(doc["ed_seed"], 32), unb64(doc["x_secret"], 32))


def _bundle(ed, x):
    return {"v": 1, "kid": _kid(ed, x), "ed_public": b64(ed), "x_public": b64(x),
            "ed_fp": "ed25519:sha256:" + hashlib.sha256(ed).hexdigest(),
            "x_fp": "x25519:sha256:" + hashlib.sha256(x).hexdigest()}


def public(me: Identity) -> Obj:
    bundle = _bundle(me.ed.public_key().public_bytes_raw(), me.x.public_key().public_bytes_raw())
    _check(bundle["kid"] == me.kid)
    return bundle


def _dh(private, remote):
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(remote))
    except ValueError:
        raise Fault(AUTH) from None
    _check(shared != bytes(32))
    return shared


def pin(bundle: Obj, ed_fp: str, x_fp: str) -> Remote:
    _check(type(bundle) is dict and type(bundle.get("v")) is int)
    ed = unb64(bundle.get("ed_public"), 32)
    x = unb64(bundle.get("x_public"), 32)
    _check(bundle == _bundle(ed, x))
    _check(bundle["ed_fp"] == ed_fp and bundle["x_fp"] == x_fp)
    _dh(X25519PrivateKey.generate(), x)
    return Remote(bundle["kid"], ed, x)


def _verify(peer, sig, message):
    raw = unb64(sig, 64)
    try:
        Ed25519PublicKey.from_public_bytes(peer.ed_public).verify(raw, message)
    except (ValueError, InvalidSignature):
        raise Fault(AUTH) from None


domain = _domain
kid = _kid
verify = _verify


def verify_record(peer: Remote, record: Record) -> None:
    verify(peer, record.sig, domain("record") + canonical(record.body))


def _traffic(transcript, sender, receiver, shared):
    info = _domain("traffic") + canonical([sender, receiver])
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=transcript, info=info).derive(shared)


class Handshake:
    """Tek kullanımlı. Bir adım hata verirse aynı aday sürdürülemez."""

    def __init__(self, me: Identity, peer: Remote, role: str):
        self._deadline = time.monotonic() + 10
        _check(role in ("client", "server"))
        local = public(me)
        _check(peer.kid == _kid(peer.ed_public, peer.x_public))
        _check(len(peer.ed_public) == len(peer.x_public) == 32)
        _check(local["ed_public"] != b64(peer.ed_public))
        _check(local["x_public"] != b64(peer.x_public))
        self._me, self._peer = me, peer
        self._role = role
        self._other = "server" if role == "client" else "client"
        self._eph = X25519PrivateKey.generate()
        self._hello = {"v": 1, "type": "hello", "role": role, "src": me.kid,
                       "dst": peer.kid, "challenge": b64(secrets.token_bytes(32)),
                       "eph": b64(self._eph.public_key().public_bytes_raw())}
        self._state = "hello" if role == "client" else "accept"

    def _take(self, step):
        state, self._state = self._state, "closed"
        _check(state == step)
        if time.monotonic() >= self._deadline:
            raise Fault(TIMEOUT)

    def hello(self) -> Obj:
        self._take("hello")
        self._state = "accept" if self._role == "client" else "verify"
        return self._hello.copy()

    def accept_hello(self, other: Obj) -> None:
        self._take("accept")
        validate(other, "hello")
        _check(other["role"] == self._other and other["src"] == self._peer.kid
               and other["dst"] == self._me.kid)
        hellos = [self._hello, other] if self._role == "client" else [other, self._hello]
        self._t = hashlib.sha256(_domain("transcript") + canonical(hellos)).digest()
        self._stream = stream_id(hellos[1]["src"], hellos[0]["src"])
        remote_e = unb64(other["eph"], 32)
        ee = _dh(self._eph, remote_e)
        ex = _dh(self._eph, self._peer.x_public)
        xe = _dh(self._me.x, remote_e)
        self._tx = _traffic(self._t, self._me.kid, self._peer.kid, ee + ex + xe)
        self._rx = _traffic(self._t, self._peer.kid, self._me.kid, ee + xe + ex)
        self._state = "auth" if self._role == "client" else "hello"

    def auth(self) -> Obj:
        self._take("auth")
        sig = self._me.ed.sign(_domain("auth/" + self._role) + self._t)
        self._state = "verify" if self._role == "client" else "finish"
        return {"v": 1, "type": "auth", "role": self._role, "sid": self._t.hex(), "sig": b64(sig)}

    def verify_auth(self, auth: Obj) -> None:
        self._take("verify")
        validate(auth, "auth")
        _check(auth["role"] == self._other and auth["sid"] == self._t.hex())
        _verify(self._peer, auth["sig"], _domain("auth/" + self._other) + self._t)
        self._state = "finish" if self._role == "client" else "auth"

    def finish(self) -> Session:
        self._take("finish")
        return Session(self._t.hex(), self._tx, self._rx, time.monotonic(),
                       self._me.kid, self._peer.kid, self._stream)


def begin(me: Identity, peer: Remote, role: str) -> Handshake:
    return Handshake(me, peer, role)


def sign(me: Identity, body: Obj) -> Record:
    validate_body(body)
    _check(body["src"] == me.kid)
    raw = canonical(body)
    sig = b64(me.ed.sign(_domain("record") + raw))
    # Kapsayıcı da derinlik ve düğüm sınırına dahil. Gövdenin kopyasını sakla.
    signed = decode(canonical({"body": body, "sig": sig}), MAX_PLAIN)
    return Record(signed["body"], sig)


def _active(session):
    if session.closed or max(session.tx_ctr, session.rx_ctr) >= MAX_CTR:
        session.closed = True
        raise Fault(CLOSED)
    if time.monotonic() - session.started >= 86400:
        session.closed = True
        raise Fault(TIMEOUT)


def _direction(session, body, sender, receiver):
    _check(body["stream"] == session.stream and body["src"] == sender and body["dst"] == receiver)


def _nonce(counter):
    return counter.to_bytes(12, "big")


def seal(session: Session, record: Record) -> Obj:
    _active(session)
    # Hata olursa sayaç geri alınmaz, oturum kapalı kalır.
    session.closed = True
    session.tx_ctr += 1
    validate_body(record.body)
    _direction(session, record.body, session.local_kid, session.peer_kid)
    unb64(record.sig, 64)
    plain = canonical({"body": record.body, "sig": record.sig})
    if len(plain) > MAX_PLAIN:
        raise Fault(TOO_LARGE)
    header = {"v": 1, "type": "box", "sid": session.sid, "ctr": session.tx_ctr}
    aad = _domain("box") + canonical(header)
    try:
        ct = ChaCha20Poly1305(session.tx_key).encrypt(_nonce(session.tx_ctr), plain, aad)
    except (ValueError, OverflowError):
        raise Fault(INTERNAL) from None
    box = {**header, "ct": b64(ct)}
    if len(canonical(box)) > MAX_BOX:
        raise Fault(TOO_LARGE)
    session.closed = False
    return box


def open_box(session: Session, peer: Remote, box: Obj) -> Record:
    _active(session)
    session.closed = True
    ct = box_ciphertext(box)
    _check(box["sid"] == session.sid and box["ctr"] == session.rx_ctr + 1)
    _check(peer.kid == session.peer_kid == _kid(peer.ed_public, peer.x_public))
    header = box.copy()
    del header["ct"]
    aad = _domain("box") + canonical(header)
    try:
        plain = ChaCha20Poly1305(session.rx_key).decrypt(_nonce(box["ctr"]), ct, aad)
    except InvalidTag:
        raise Fault(AUTH) from None
    signed = decode(plain, MAX_PLAIN)
    if signed.keys() != {"body", "sig"}:
        raise Fault(SCHEMA)
    body, sig = signed["body"], signed["sig"]
    _verify(peer, sig, _domain("record") + canonical(body))
    validate_body(body)
    _direction(session, body, peer.kid, session.local_kid)
    if body["type"] in CONTROL:
        validate_data(body["type"], body["data"])
    session.rx_ctr = box["ctr"]
    session.closed = False
    return Record(body, sig)
