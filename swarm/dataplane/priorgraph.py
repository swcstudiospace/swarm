"""CF-SWARM-10: what earlier graphs teach the plan being made. Planning always proceeds; an unanswered read is marked."""
from __future__ import annotations

import logging
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import substrate_tee
from .config import settings
from .remote import Remote

_LOG = logging.getLogger(__name__)
FEATURE = "CF-SWARM-10"
LIMIT = 5


def query(remote: Remote, *, goal: str, repo: str, head: str) -> dict[str, Any]:
    """{"degraded", "reason", "hits": [{"graph", "outcome", "similarity", "lessons"}]}."""
    made = remote.create(FEATURE, {"operation": "similarity", "repo": repo, "goal": goal[:2000], "limit": LIMIT,
                                   "repoHead": head})
    record = made.record
    if made.ok:
        key = str(record.get("key"))
        remote.act(FEATURE, key, "ask-again" if record.get("state") == "served" else "plan")
        record = remote.get(FEATURE, key).record
    if record.get("state") != "served":
        why = (record.get("data") or {}).get("reason") or made.detail or "the prior-graph read did not answer"
        return {"degraded": True, "reason": str(why)[:300], "hits": []}
    raw = (record.get("data") or {}).get("hits")
    if not isinstance(raw, list):  # a served record without hits is a server fault, not bad arguments
        return {"degraded": True, "reason": "the prior-graph read served no hits", "hits": []}
    hits = [{"graph": h.get("graphId"), "outcome": h.get("outcome"), "similarity": h.get("similarity"),
             "lessons": list(h.get("lessonRefs", []))} for h in raw if isinstance(h, dict)]
    return {"degraded": False, "reason": None, "hits": hits}


def planning_priors(goal: str, root: str | Path, *, env: Mapping[str, str] | None = None,
                    remote: Remote | None = None) -> dict[str, Any] | None:
    """The plan record's `prior_graphs`, or None when the transport is off."""
    try:
        if "priorgraph" not in settings(env).remote:
            return None
        repo = substrate_tee.repo_slug(root)
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=10, check=True).stdout.strip()
        return query(remote or Remote(Path(root), env), goal=goal, repo=repo, head=head)
    except Exception as exc:  # noqa: BLE001 - planning never halts on the plane
        _LOG.warning("prior graphs unavailable", exc_info=True)
        return {"degraded": True, "reason": type(exc).__name__, "hits": []}
