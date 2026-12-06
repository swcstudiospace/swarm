"""Gate-verdict evidence citations (X6 ledger audit spine).

Pure citation builder: given a gate verdict and a proof bundle, return
citable references. A ledger-source proof cites ledger seqs/entry ids; a
local-source proof cites local msg_ids and is always marked local-only
(never "chain intact"); unknown provenance stays marked unknown and is
never upgraded to ledger or local.

Provenance survives log rotation via the handover bundle digest, never
via a log path: this module takes no file paths, only an optional
handover-digest echo.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

LEDGER = "ledger"
LOCAL = "local"
UNKNOWN = "unknown"

SOURCES = (LEDGER, LOCAL, UNKNOWN)

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")

__all__ = [
    "LEDGER",
    "LOCAL",
    "UNKNOWN",
    "SOURCES",
    "cite_gate_evidence",
    "cite_gate_evidences",
]


def _text(value: object) -> str | None:
    """A stripped non-blank string, else None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _source_of(proof: Mapping[str, Any] | None) -> str:
    """The proof's labeled source, or ``unknown`` when it names none we know."""
    if isinstance(proof, Mapping):
        claimed = _text(proof.get("source"))
        if claimed is not None and claimed.lower() in (LEDGER, LOCAL):
            return claimed.lower()
    return UNKNOWN


def _ledger_ref(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """The citable ledger identity of one proof event, or None when it has none."""
    entry_id = _text(event.get("entry_id")) or _text(event.get("entryId"))
    seq = event.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int):
        seq = None
    if entry_id is None and seq is None:
        return None
    ref: dict[str, Any] = {}
    if seq is not None:
        ref["seq"] = seq
    if entry_id is not None:
        ref["entry_id"] = entry_id
    return ref


def _local_ref(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """The citable local identity of one proof event, or None when it has none."""
    msg_id = _text(event.get("msg_id")) or _text(event.get("msgId"))
    if msg_id is None:
        return None
    return {"msg_id": msg_id}


def _handover_echo(value: object) -> str | None:
    """Echo a handover digest only when it is a well-formed ``sha256:<hex>``."""
    if isinstance(value, str) and _DIGEST_RE.match(value):
        return value
    return None


def cite_gate_evidence(
    verdict: Mapping[str, Any] | None,
    proof: Mapping[str, Any] | None,
    *,
    handover_digest: str | None = None,
) -> dict[str, Any]:
    """Citable references for one gate verdict from a proof bundle.

    ``verdict`` is a gate-verdict row (as from ``TaskStore.latest_verdicts``:
    ``gate``/``verdict``/``task_id`` are read when present). ``proof`` is a
    proof bundle with a ``source`` label (``ledger`` or ``local``) and an
    ``events`` list. ``handover_digest`` names the handover bundle that
    carries provenance across log rotation; it is echoed, never derived.
    """
    row = verdict if isinstance(verdict, Mapping) else {}
    gate = _text(row.get("gate"))
    value = _text(row.get("verdict"))
    task_id = _text(row.get("task_id"))
    source = _source_of(proof if isinstance(proof, Mapping) else None)
    events = proof.get("events") if isinstance(proof, Mapping) else None
    items = events if isinstance(events, list) else []
    digest = _handover_echo(handover_digest)

    if source == LEDGER:
        refs = [_ledger_ref(e) for e in items if isinstance(e, Mapping)]
        refs = [r for r in refs if r is not None]
        if refs:
            note = f"ledger-governed citation: {len(refs)} ref(s) by seq/entry id"
        else:
            note = "ledger-labeled proof carries no seq/entry-id refs; cites nothing"
        return {
            "gate": gate,
            "verdict": value,
            "task_id": task_id,
            "source": LEDGER,
            "local_only": False,
            "refs": refs,
            "handover_digest": digest,
            "note": note,
        }
    if source == LOCAL:
        refs = [_local_ref(e) for e in items if isinstance(e, Mapping)]
        refs = [r for r in refs if r is not None]
        via = digest if digest is not None else "unbound"
        return {
            "gate": gate,
            "verdict": value,
            "task_id": task_id,
            "source": LOCAL,
            "local_only": True,
            "refs": refs,
            "handover_digest": digest,
            "note": (
                f"local-only proof by msg_id ({len(refs)} ref(s)); never 'chain intact'; provenance via handover {via}, never via log paths"
            ),
        }
    return {
        "gate": gate,
        "verdict": value,
        "task_id": task_id,
        "source": UNKNOWN,
        "local_only": False,
        "refs": [],
        "handover_digest": digest,
        "note": "unknown provenance; not citable and never upgraded",
    }


def cite_gate_evidences(
    verdicts: Mapping[str, Mapping[str, Any]],
    proof: Mapping[str, Any] | None,
    *,
    handover_digest: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Citations for every verdict in a ``{gate: row}`` map (as from ``latest_verdicts``)."""
    rows = verdicts if isinstance(verdicts, Mapping) else {}
    return {gate: cite_gate_evidence(row, proof, handover_digest=handover_digest) for gate, row in rows.items()}
