#!/usr/bin/env python3
"""JetStream publisher for the Swarm continuum bridge (adapted from Core, Wave 4).

Usage: continuum_publish.py <subject> <json-file>

Publishes the file's bytes to the JetStream subject and prints the
ack (stream + seq). The NATS token is extracted at runtime from the
authorization block of CONTINUUM_NATS_CONF (default
/etc/omega-plane-nats/nats-server.conf) — or read from
CONTINUUM_NATS_TOKEN_FILE when that is set — and is never printed.
Server URL comes from CONTINUUM_NATS_URL (default nats://127.0.0.1:4422).
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path


def _token() -> str:
    token_file = os.environ.get("CONTINUUM_NATS_TOKEN_FILE")
    if token_file:
        return Path(token_file).read_text(encoding="utf-8").strip()
    conf = Path(os.environ.get("CONTINUUM_NATS_CONF", "/etc/omega-plane-nats/nats-server.conf"))
    text = conf.read_text(encoding="utf-8")
    match = re.search(r"authorization\s*\{\s*token:\s*\"?([^\"\s}]+)\"?", text)
    if not match:
        raise RuntimeError(f"no authorization token found in {conf}")
    return match.group(1)


async def main() -> None:
    subject, path = sys.argv[1], sys.argv[2]
    data = Path(path).read_bytes()
    import nats  # nats-py, from the continuum-tools venv

    nc = await nats.connect(
        os.environ.get("CONTINUUM_NATS_URL", "nats://127.0.0.1:4422"),
        token=_token(),
        max_reconnect_attempts=2,
        connect_timeout=10,
    )
    try:
        js = nc.jetstream()
        msg_id = sys.argv[3] if len(sys.argv) > 3 else None
        try:
            if msg_id:  # per-seq dedup: bridge crash-replay republishes safely
                ack = await js.publish(subject, data, headers={"Nats-Msg-Id": msg_id})
            else:
                ack = await js.publish(subject, data)
        except TypeError:  # older nats-py without headers support
            ack = await js.publish(subject, data)
        print(f"published {subject} seq={ack.seq} stream={ack.stream}")
    finally:
        await nc.close()


if __name__ == "__main__":
    asyncio.run(main())
