"""Fabric cache plane client (E11, SPE-47422): DragonflyDB / Redis, cache only.

Swarm finally holds a real client for the fabric cache class named by
the store law (``swarm/fabric.py``: Dragonfly/Redis = cache). Before
this module there was no Dragonfly/Redis call site in Swarm at all
(forensic section 2): the pstack verdict cache degraded to a local
dict as its *only* mode, and the frontier cache was per-process.

Law (fabric store law, ADR 0004; Phase 4 pattern
``swarm/disciplined_cache.py``, PR #132): the cache is NEVER the sole
holder of state. Verdicts and frontier state remain re-derivable from
their records (the run record / the index truth); this plane holds
copies. When the plane is down or unconfigured, callers degrade to the
labelled local fallback -- never a false hit, never a silent claim
that the fabric served a value it did not.

Endpoint discovery: ``DRAGONFLY_URL`` (the Substrate fabric
convention; ``redis://host:port/db``), falling back to
``SWARM_FABRIC_CACHE_URL`` / ``FABRIC_CACHE_URL``. No default endpoint
is invented: unset means unconfigured, and unconfigured means local.

Stdlib only: a minimal RESP client over a socket, so no new
dependency enters the tree. Values are JSON-encoded by the mapping /
``*_json`` helpers; keys are namespaced under ``swarm:``.
"""

from __future__ import annotations

import json
import os
import socket
from typing import Any, Callable, Iterator, Mapping, MutableMapping
from urllib.parse import unquote, urlparse
from .continuum import kernel

__all__ = [
    "ENV_VARS",
    "FabricCacheClient",
    "FabricCacheMapping",
    "FabricCacheUnavailable",
    "connect_from_env",
    "parse_cache_url",
    "plane_label_for_url",
]

#: Env vars consulted for the plane endpoint, in order.
ENV_VARS = ("DRAGONFLY_URL", "SWARM_FABRIC_CACHE_URL", "FABRIC_CACHE_URL")

DEFAULT_NAMESPACE = "swarm"


class FabricCacheUnavailable(RuntimeError):
    """The fabric cache plane cannot serve this operation (down/refused/bad reply)."""


def parse_cache_url(url: str) -> dict[str, Any]:
    """Parse a ``redis://``/``rediss://`` URL into connection parts.

    Raises :class:`FabricCacheUnavailable` on a shape this client
    cannot honour. The password is returned for the AUTH command only;
    it never appears in labels or records (see :func:`plane_label_for_url`).
    """
    text = (url or "").strip()
    if not text:
        raise FabricCacheUnavailable("empty cache URL")
    parsed = urlparse(text)
    if parsed.scheme not in ("redis", "rediss"):
        raise FabricCacheUnavailable(f"unsupported cache URL scheme: {parsed.scheme!r}")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 6379
    db = 0
    path = (parsed.path or "").lstrip("/")
    if path:
        try:
            db = int(path.split("/")[0])
        except ValueError as exc:
            raise FabricCacheUnavailable(f"bad db index in cache URL: {path!r}") from exc
    return {
        "host": host,
        "port": port,
        "db": db,
        "username": unquote(parsed.username) if parsed.username else None,
        "password": unquote(parsed.password) if parsed.password else None,
        "tls": parsed.scheme == "rediss",
    }


def plane_label_for_url(url: str) -> str:
    """A credential-free label for a cache URL, safe for run records."""
    try:
        parts = parse_cache_url(url)
    except FabricCacheUnavailable:
        return "fabric-cache:unparseable-url"
    return "dragonfly@%s:%s/%s" % (parts["host"], parts["port"], parts["db"])


class _RespTransport:
    """One RESP connection: send a command array, read one reply."""

    def __init__(self, parts: Mapping[str, Any], timeout: float) -> None:
        self._timeout = timeout
        sock = socket.create_connection((parts["host"], int(parts["port"])), timeout=timeout)
        sock.settimeout(timeout)
        self._sock = sock
        self._buf = b""
        try:
            if parts.get("password"):
                args = [parts["password"]]
                if parts.get("username"):
                    args = [parts["username"], parts["password"]]
                self.command("AUTH", *args)
            if int(parts.get("db") or 0):
                self.command("SELECT", str(int(parts["db"])))
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass

    def _receive_until(self, ready: Callable[[bytes], bool]) -> None:
        """Buffer socket reads until ``ready(buffer)`` holds."""

        def receive(buffered: bytes) -> bytes | kernel.Land[None]:
            if ready(buffered):
                return kernel.Land(None)
            chunk = self._sock.recv(65536)
            if not chunk:
                raise FabricCacheUnavailable("cache plane closed the connection")
            self._buf = buffered + chunk
            return self._buf

        kernel.drive(receive, self._buf)

    def _read_exact(self, n: int) -> bytes:
        self._receive_until(lambda buffered: len(buffered) >= n)
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_line(self) -> bytes:
        self._receive_until(lambda buffered: b"\r\n" in buffered)
        line, self._buf = self._buf.split(b"\r\n", 1)
        return line

    def _read_reply(self) -> Any:
        prefix = self._read_exact(1)
        if prefix == b"+":
            return self._read_line().decode("utf-8", "replace")
        if prefix == b"-":
            raise FabricCacheUnavailable("cache plane error: " + self._read_line().decode("utf-8", "replace"))
        if prefix == b":":
            return int(self._read_line())
        if prefix == b"$":
            length = int(self._read_line())
            if length == -1:
                return None
            data = self._read_exact(length)
            self._read_exact(2)
            return data
        if prefix == b"*":
            count = int(self._read_line())
            if count == -1:
                return None
            return [self._read_reply() for _ in range(count)]
        raise FabricCacheUnavailable(f"bad RESP prefix: {prefix!r}")

    def command(self, *args: str) -> Any:
        raws = (str(arg).encode("utf-8") for arg in args)
        payload = b"".join([f"*{len(args)}\r\n".encode(), *(b"$%d\r\n%s\r\n" % (len(raw), raw) for raw in raws)])
        try:
            self._sock.sendall(payload)
            return self._read_reply()
        except FabricCacheUnavailable:
            raise
        except Exception as exc:
            raise FabricCacheUnavailable(f"cache plane command failed: {exc.__class__.__name__}") from exc


class FabricCacheClient:
    """A small client for the shared fabric cache plane.

    One connection per client, opened lazily and re-opened once after
    a failure. Every failure surfaces as :class:`FabricCacheUnavailable`
    so callers can take their labelled degraded path; this client never
    fabricates a hit.
    """

    def __init__(self, url: str, *, namespace: str = DEFAULT_NAMESPACE, timeout: float = 2.0) -> None:
        self._parts = parse_cache_url(url)
        self._url = url
        self.namespace = namespace.strip(":") or DEFAULT_NAMESPACE
        self._timeout = timeout
        self._transport: _RespTransport | None = None

    @property
    def plane_label(self) -> str:
        return plane_label_for_url(self._url)

    def _conn(self) -> _RespTransport:
        if self._transport is None:
            self._transport = _RespTransport(self._parts, self._timeout)
        return self._transport

    def command(self, *args: str) -> Any:
        try:
            return self._conn().command(*args)
        except FabricCacheUnavailable:
            self.close()
            return self._conn().command(*args)

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def ping(self) -> bool:
        try:
            return bool(self.command("PING") == "PONG")
        except Exception:
            return False

    def _key(self, key: str) -> str:
        return f"{self.namespace}:{key}"

    def get(self, key: str) -> str | None:
        raw = self.command("GET", self._key(key))
        if raw is None:
            return None
        return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)

    def set(self, key: str, value: str) -> None:
        self.command("SET", self._key(key), value)

    def delete(self, key: str) -> int:
        return int(self.command("DEL", self._key(key)) or 0)

    def get_json(self, key: str) -> Any:
        raw = self.get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def set_json(self, key: str, value: Any) -> None:
        self.set(key, json.dumps(value, sort_keys=True, separators=(",", ":"), default=str))

    def scan_keys(self, pattern: str = "*") -> list[str]:
        found: list[str] = []
        prefix = f"{self.namespace}:"

        def scan_page(cursor: str) -> str | kernel.Land[list[str]]:
            reply = self.command("SCAN", cursor, "MATCH", f"{prefix}{pattern}", "COUNT", "200")
            cursor_raw, batch = reply[0], reply[1]
            following = cursor_raw.decode() if isinstance(cursor_raw, bytes) else str(cursor_raw)
            found.extend(
                (item.decode() if isinstance(item, bytes) else str(item)).removeprefix(prefix)
                for item in batch or []
            )
            return kernel.Land(found) if following == "0" else following

        return kernel.drive(scan_page, "0")

    def clear_namespace(self) -> int:
        keys = self.scan_keys("*")
        if not keys:
            return 0
        return int(self.command("DEL", *[self._key(k) for k in keys]) or 0)


class FabricCacheMapping(MutableMapping[str, Any]):
    """The plane as a mutable mapping of JSON values (DisciplinedCache-ready).

    This is the adapter Phase 4 anticipated: ``DisciplinedCache``
    accepts any mutable mapping as its cache, so the fabric plane can
    sit behind the write-through / read-repair discipline unchanged.
    A plane failure raises :class:`FabricCacheUnavailable`; the mapping
    never invents a value.
    """

    def __init__(self, client: FabricCacheClient) -> None:
        self.client = client

    def __getitem__(self, key: str) -> Any:
        value = self.client.get_json(key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key: str, value: Any) -> None:
        self.client.set_json(key, value)

    def __delitem__(self, key: str) -> None:
        if self.client.delete(key) == 0:
            raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return self.client.get(key) is not None

    def __iter__(self) -> Iterator[str]:
        return iter(self.client.scan_keys("*"))

    def __len__(self) -> int:
        return len(self.client.scan_keys("*"))


def connect_from_env(env: Mapping[str, str] | None = None, *, timeout: float = 2.0) -> FabricCacheClient | None:
    """A ping-verified client from the env, or ``None`` (unconfigured or down).

    ``None`` is the honest degraded signal: callers fall back to their
    local mode and label it. A configured-but-down plane also returns
    ``None`` here; callers that must distinguish the two can use
    :func:`configured_url`.
    """
    source = os.environ if env is None else env
    url = configured_url(source)
    if url is None:
        return None
    try:
        client = FabricCacheClient(url, timeout=timeout)
    except FabricCacheUnavailable:
        return None
    if not client.ping():
        client.close()
        return None
    return client


def configured_url(env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    return next(
        (value.strip() for value in map(source.get, ENV_VARS) if isinstance(value, str) and value.strip()),
        None,
    )
