"""Hatlar arasında paylaşılan değerler ve süreç sınırları."""

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

Obj = dict[str, Any]
Raw = bytes
Id = str
Ms = int

# Hizmet hesabı adı. Mevcut "kovan" hesabıyla çakışmaması için "kovand" kullanılır.
SERVICE_USER = "kovand"

BUSY = "busy"
STORAGE = "storage"
GAP = "gap"
SCHEMA = "schema"
POLICY = "policy"
TOO_LARGE = "too_large"
UNKNOWN_REF = "unknown_ref"
STALE_CATALOG = "stale_catalog"
HASH_MISMATCH = "hash_mismatch"
BAD_OFFSET = "bad_offset"
CONFLICT = "conflict"
DESYNC = "desync"
INTERNAL = "internal"

TEMPORARY = frozenset({BUSY, STORAGE, GAP})
PERMANENT = frozenset({SCHEMA, POLICY, TOO_LARGE, UNKNOWN_REF, STALE_CATALOG,
                       HASH_MISMATCH, BAD_OFFSET})
ERROR_CODES = frozenset({CONFLICT, DESYNC, INTERNAL})

# Yalnız yerel hatalar
AUTH = "auth"
TIMEOUT = "timeout"
CLOSED = "closed"


class Fault(Exception):
    def __init__(self, code: str, field: str | None = None, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.field = field
        self.retryable = retryable


class Clock:
    def wall_ms(self) -> Ms:
        return time.time_ns() // 1_000_000

    def monotonic(self) -> float:
        return time.monotonic()


class Socket(Protocol):
    async def recv(self) -> str | Raw: ...
    async def send(self, message: str) -> None: ...
    async def ping(self, data: Raw) -> Awaitable[float]: ...
    async def close(self, code: int = 1000, reason: str = "") -> None: ...


class Tx(Protocol):
    def one(self, sql: str, params: tuple) -> Obj | None: ...
    def all(self, sql: str, params: tuple) -> list[Obj]: ...
    def execute(self, sql: str, params: tuple) -> int: ...


@dataclass(frozen=True)
class Peer:
    uid: int
    gid: int
    pid: int


@dataclass(frozen=True)
class Config:
    raw: Obj = field(repr=False)
    rev: str


@dataclass(frozen=True)
class Identity:
    kid: str
    ed: Ed25519PrivateKey = field(repr=False)
    x: X25519PrivateKey = field(repr=False)


@dataclass(frozen=True)
class Remote:
    kid: str
    ed_public: Raw
    x_public: Raw


@dataclass
class Session:
    sid: str
    tx_key: Raw = field(repr=False)
    rx_key: Raw = field(repr=False)
    started: float
    local_kid: str
    peer_kid: str
    stream: str
    # Son kullanılan sayaçlar. İlk zarf 1 alır.
    tx_ctr: int = 0
    rx_ctr: int = 0
    closed: bool = False


@dataclass(frozen=True)
class Record:
    body: Obj = field(repr=False)
    sig: str = field(repr=False)


@dataclass(frozen=True)
class Effect:
    code: str
    detail: Obj = field(repr=False)


@dataclass(frozen=True)
class Event:
    cursor: int
    kind: str
    item_id: Id | None
    created: Ms
    # Olay bir kullanıcı öğesine bağlıysa yerel sıra ve yön. İçerik taşımaz.
    n: int | None = None
    dir: str | None = None


@dataclass
class Context:
    mode: str
    root: Path
    clock: Clock
    cfg: Config
    me: Identity
    peer: Remote | None
    store: Any
    delivery: Any
    stop: asyncio.Event
    wake: asyncio.Event
