"""E11 (SPE-47422): fabric cache plane contract tests.

A minimal in-process RESP server stands in for Dragonfly/Redis so the
contract runs in CI with no service: the client speaks real RESP over
a real socket to it. The contract under test:

- hit/miss + generation discipline for the verdict cache (keys are
  diff hash + generation, per ``swarm/profiles/pstack.py``);
- cross-instance (cross-session/process analogue) reuse on the plane;
- cache-down -> labelled local fallback, never a false hit;
- the frontier entry lives on the plane and generation mismatch still
  takes the index path;
- DisciplinedCache (Phase 4) over the plane mapping: cache loss loses
  nothing -- values are re-derived from the authoritative store;
- the bench, given a plane client, labels its source as the real
  plane (not ``local-fallback``) and publishes measured latencies.
"""

from __future__ import annotations

import json
import socket
import threading

import pytest

from swarm import fabric_cache, frontier_cache, store_bench
from swarm.disciplined_cache import DictStore, DisciplinedCache
from swarm.profiles import pstack


class _RespServer:
    """A tiny RESP server: PING/AUTH/SELECT/GET/SET/DEL/SCAN."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self._lock = threading.Lock()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"redis://127.0.0.1:{self.port}/0"

    def close(self) -> None:
        self._stop = True
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except Exception:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    @staticmethod
    def _read_command(conn: socket.socket, buf: bytes) -> tuple[list[bytes], bytes]:
        def line(b: bytes) -> tuple[bytes, bytes]:
            while b"\r\n" not in b:
                chunk = conn.recv(65536)
                if not chunk:
                    raise ConnectionError("closed")
                b += chunk
            head, b = b.split(b"\r\n", 1)
            return head, b

        def exact(b: bytes, n: int) -> tuple[bytes, bytes]:
            while len(b) < n:
                chunk = conn.recv(65536)
                if not chunk:
                    raise ConnectionError("closed")
                b += chunk
            return b[:n], b[n:]

        head, buf = line(buf)
        assert head.startswith(b"*")
        args: list[bytes] = []
        for _ in range(int(head[1:])):
            size, buf = line(buf)
            raw, buf = exact(buf, int(size[1:]))
            _crlf, buf = exact(buf, 2)
            args.append(raw)
        return args, buf

    def _handle(self, conn: socket.socket) -> None:
        buf = b""
        with conn:
            while not self._stop:
                try:
                    args, buf = self._read_command(conn, buf)
                except Exception:
                    return
                conn.sendall(self._reply(args))

    def _reply(self, args: list[bytes]) -> bytes:
        cmd = args[0].decode().upper() if args else ""
        with self._lock:
            if cmd == "PING":
                return b"+PONG\r\n"
            if cmd in ("AUTH", "SELECT"):
                return b"+OK\r\n"
            if cmd == "GET":
                value = self.data.get(args[1].decode())
                if value is None:
                    return b"$-1\r\n"
                return b"$%d\r\n%s\r\n" % (len(value), value)
            if cmd == "SET":
                self.data[args[1].decode()] = args[2]
                return b"+OK\r\n"
            if cmd == "DEL":
                n = sum(1 for a in args[1:] if self.data.pop(a.decode(), None) is not None)
                return b":%d\r\n" % n
            if cmd == "SCAN":
                match = args[args.index(b"MATCH") + 1].decode() if b"MATCH" in args else "*"
                prefix = match.rstrip("*")
                keys = [k for k in self.data if k.startswith(prefix)]
                body = b"".join(b"$%d\r\n%s\r\n" % (len(k.encode()), k.encode()) for k in keys)
                return b"*2\r\n$1\r\n0\r\n*%d\r\n%s" % (len(keys), body)
        return b"-ERR unknown\r\n"


@pytest.fixture()
def plane():
    server = _RespServer()
    client = fabric_cache.FabricCacheClient(server.url, namespace="swarm-test-e11")
    try:
        yield server, client
    finally:
        client.close()
        server.close()


def _other_client(server: _RespServer) -> fabric_cache.FabricCacheClient:
    return fabric_cache.FabricCacheClient(server.url, namespace="swarm-test-e11")


# ---- client + plane basics ----------------------------------------------------


def test_client_roundtrip_and_cross_instance_reuse(plane) -> None:
    server, client = plane
    assert client.ping() is True
    assert client.get_json("missing") is None  # a miss is a miss, never invented
    client.set_json("k", {"verdict": "pass", "n": 1})
    other = _other_client(server)
    try:
        assert other.get_json("k") == {"verdict": "pass", "n": 1}  # shared plane, second instance
    finally:
        other.close()
    assert "secret" not in client.plane_label


def test_plane_label_never_carries_credentials() -> None:
    label = fabric_cache.plane_label_for_url("redis://user:hunter2@127.0.0.1:26379/2")
    assert label == "dragonfly@127.0.0.1:26379/2"
    assert "hunter2" not in label


def test_connect_from_env_unconfigured_and_down() -> None:
    assert fabric_cache.connect_from_env({}) is None
    assert fabric_cache.connect_from_env({"DRAGONFLY_URL": "redis://127.0.0.1:1/0"}) is None


def test_mapping_behind_disciplined_cache_recovers_from_store(plane) -> None:
    _server, client = plane
    store = DictStore()
    cache = DisciplinedCache(store, cache=fabric_cache.FabricCacheMapping(client))
    cache.put("verdict:1", {"verdict": "pass"})
    assert store.load("verdict:1") == {"verdict": "pass"}  # truth is in the store, not only the cache
    cache.drop_cache()  # total plane-cache loss for this namespace
    assert cache.get("verdict:1") == {"verdict": "pass"}  # re-derived from the store
    assert cache.stats()["repairs"] == 1


# ---- verdict cache on the plane ------------------------------------------------


def test_verdict_cache_hit_miss_and_generation_discipline(plane) -> None:
    server, client = plane
    cache = pstack.VerdictCache(fabric_client=client)
    assert cache.backend == "fabric-cache"
    assert cache.plane == client.plane_label
    key1 = pstack.cache_key(pstack.hash_diff("diff x"), 1)
    key2 = pstack.cache_key(pstack.hash_diff("diff x"), 2)
    assert cache.get(key1) is None and cache.misses == 1
    cache.put(key1, {"status": "verified"})
    assert cache.get(key1) == {"status": "verified"} and cache.hits == 1
    # Generation bump = a different key: the stale verdict is never served.
    assert cache.get(key2) is None
    # Cross-instance: a second cache over the same plane sees the verdict.
    other = pstack.VerdictCache(fabric_client=_other_client(server))
    try:
        assert other.get(key1) == {"status": "verified"}
        assert other.backend == "fabric-cache"
    finally:
        other._fabric.close()  # type: ignore[union-attr]


def test_verdict_cache_down_degrades_labelled_never_false_hit() -> None:
    dead = fabric_cache.FabricCacheClient("redis://127.0.0.1:1/0", namespace="swarm-test-e11", timeout=0.2)
    cache = pstack.VerdictCache(fabric_client=dead)
    assert cache.backend == "local-fallback"  # labelled degraded mode
    assert cache.plane is None
    assert cache.get("nope:1") is None  # a down plane yields a miss, not a fabricated hit
    cache.put("k:1", {"status": "verified"})  # local fallback still functions, labelled
    assert cache.get("k:1") == {"status": "verified"}
    assert cache.backend == "local-fallback"


def test_cache_backend_reports_real_plane(plane) -> None:
    server, _client = plane
    assert pstack.cache_backend({"DRAGONFLY_URL": server.url}) == ("up", "fabric-cache")
    assert pstack.cache_backend({"DRAGONFLY_URL": "redis://127.0.0.1:1/0"}) == ("down", "local-fallback")
    state, backend = pstack.cache_backend({})
    assert backend == "local-fallback" and state  # unconfigured stays the honest fallback


# ---- frontier cache on the plane ------------------------------------------------


def test_frontier_entry_on_plane_hit_and_generation_mismatch(plane) -> None:
    _server, client = plane
    frontier_cache.reset()
    try:
        assert frontier_cache.publish_frontier("g1", {"generation": 3, "fabric_ready": ["a"]}, client=client) is True
        frontier_cache.note_generation("g1", 3)
        hit = frontier_cache.read_via_fabric("g1", ["a"], client=client, index_fetch=lambda: {"generation": 9, "fabric_ready": ["z"]})
        assert hit["source"] == "view" and hit["cache_reason"] == "view-hit" and hit["generation"] == 3
        # Index teaches generation 4: the plane entry at 3 must now miss.
        frontier_cache.note_generation("g1", 4)
        miss = frontier_cache.read_via_fabric(
            "g1", ["a"], client=client, index_fetch=lambda: {"generation": 4, "fabric_ready": ["a", "b"]}
        )
        assert miss["source"] == "index" and miss["cache_reason"] == "generation-mismatch" and miss["degraded"] is True
    finally:
        frontier_cache.reset()


def test_frontier_publish_without_plane_is_labelled_degradation() -> None:
    assert frontier_cache.publish_frontier("g", {"generation": 1}, env={}) is False
    assert frontier_cache.fabric_view_fetch("g", env={}) is None


# ---- bench against the plane ----------------------------------------------------


def test_bench_measures_real_plane_and_labels_it(plane) -> None:
    _server, client = plane
    lever = store_bench.bench_dragonfly_cache(replays=24, bump_every=12, client=client)
    assert lever["source"].startswith("fabric-cache-plane (")
    assert "local-fallback" not in lever["source"]
    assert "simulated" not in lever["source"]
    after = lever["after"]
    assert after["stale_hits"] == 0
    assert after["hit_rate"] > 0.0
    assert after["view_reads_measured"] > 0
    assert after["view_latency_mean_ms"] is not None
    assert json.dumps(lever)  # the run record is serialisable as published
