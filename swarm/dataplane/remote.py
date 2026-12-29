"""The client side of the Substrate data plane tools and of the ledger events the server features read.

Every call is made with the named agent's own credential. A reply is `ok`, `refused` (the server judged the request and
said no, so sending it again cannot succeed) or `down` (no usable answer: retry later); nothing here raises for an
unreachable server.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import substrate_client, substrate_lease, substrate_tee, workspace as workspace_mod

_UNSAFE = re.compile(r"[^A-Za-z0-9._:-]")
#: error codes that are a verdict on the request itself; an outage, a disabled surface or a bad token is not one
_VERDICTS = frozenset({"dataplane.invalid-input", "dataplane.refused", "dataplane.wrong-state"})


@dataclass(frozen=True)
class Reply:
    status: str
    body: dict[str, Any] = field(default_factory=dict)
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def record(self) -> dict[str, Any]:
        value = self.body.get("record")
        return value if isinstance(value, dict) else {}


#: (tool, arguments, agent id) -> outcome
Call = Callable[[str, dict[str, Any], str], substrate_client.Outcome]
#: (event body, agent id) -> accepted
Post = Callable[[dict[str, Any], str], bool]


def _call(workspace: Path, env: Mapping[str, str]) -> Call:
    def call(tool: str, arguments: dict[str, Any], agent: str) -> substrate_client.Outcome:
        if agent == "A01":
            return substrate_client.mcp_call_outcome(tool, arguments, env, surface=substrate_tee.ORCH_SURFACE)
        return substrate_lease._call(tool, arguments, agent, workspace, env)
    return call


def _post(workspace: Path, env: Mapping[str, str]) -> Post:
    def post(body: dict[str, Any], agent: str) -> bool:
        own: Mapping[str, str] = env
        if agent != "A01":
            token, _source, _problem = workspace_mod.credential(agent, workspace, env)
            if token is None:
                return False
            own = {**{k: v for k, v in env.items() if not workspace_mod.carries_token(k)}, workspace_mod.TOKEN: token}
        got = substrate_client.rest_post("/events", body, own, surface=body["surface"] if agent == "A01" else None)
        return got is not None and 200 <= got[0] < 300
    return post


class Remote:
    def __init__(self, workspace: Path, env: Mapping[str, str] | None = None, *,
                 call: Call | None = None, post: Post | None = None) -> None:
        self.env: Mapping[str, str] = os.environ if env is None else env
        self._call = call or _call(workspace, self.env)
        self._post = post or _post(workspace, self.env)

    def tool(self, name: str, arguments: dict[str, Any], agent: str = "A01") -> Reply:
        outcome = self._call(name, arguments, agent)
        value = outcome.value if isinstance(outcome.value, dict) else None
        if outcome.status == "ok" and value is not None and value.get("ok") is not False:
            return Reply("ok", value)
        body = value or {}
        def _code(node: Any) -> Any:
            if not isinstance(node, dict):
                return None
            return node.get("code") or _code(node.get("error")) or _code(node.get("result")) or _code(node.get("body"))
        # the server words every error this way, an outage included: only the verdict codes are refusals
        status = "refused" if _code(body) in _VERDICTS else "down"
        return Reply(status, body, (outcome.detail or str(body.get("error", "")) or outcome.status)[:300])

    def create(self, feature: str, data: dict[str, Any], agent: str = "A01") -> Reply:
        return self.tool("dataplane_act", {"feature": feature, "action": "create", "input": data}, agent)

    def act(self, feature: str, key: str, action: str, data: dict[str, Any] | None = None, agent: str = "A01") -> Reply:
        args: dict[str, Any] = {"feature": feature, "action": action, "key": key}
        return self.tool("dataplane_act", args if data is None else {**args, "input": data}, agent)

    def get(self, feature: str, key: str, agent: str = "A01") -> Reply:
        return self.tool("dataplane_get", {"feature": feature, "key": key}, agent)

    def find(self, feature: str, prefix: str, states: list[str], agent: str = "A01") -> list[dict[str, Any]]:
        got = self.tool("dataplane_get", {"feature": feature, "key_prefix": prefix, "state": states, "limit": 20}, agent)
        records = got.body.get("records")
        return records if got.ok and isinstance(records, list) else []

    def query(self, feature: str, name: str, data: dict[str, Any], agent: str = "A01") -> Reply:
        return self.tool("dataplane_query", {"feature": feature, "query": name, "input": data}, agent)

    def publish(self, action: str, summary: str, payload: dict[str, Any], *, agent: str = "A01", graph_id: str | None = None,
                node_id: str | None = None, session_id: str | None = None, key: str | None = None) -> bool:
        """One ledger event whose `payload.action` the server features match on."""
        surface = substrate_tee.AGENT_SURFACES.get(agent)
        if surface is None:
            return False
        session = session_id or (substrate_tee.session_id(agent, graph_id, self.env) if graph_id else None)
        body: dict[str, Any] = {
            "kind": "note", "summary": summary[:500], "surface": surface, "actor": "agent",
            "payload": {"action": action, **payload}}
        body.update({name: value for name, value in (("graph_id", graph_id), ("node_id", node_id), ("session_id", session))
                     if value})
        if key:
            body["idempotency_key"] = _UNSAFE.sub("-", key)[:128]
        return self._post(body, agent)
