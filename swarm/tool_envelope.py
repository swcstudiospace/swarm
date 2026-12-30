"""Strict XML envelope for a single tool invocation result (spec n4)."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from xml.sax.saxutils import escape, quoteattr

from .continuum import kernel

__all__ = [
    "MAX_DEPTH",
    "MAX_ENVELOPE_BYTES",
    "EnvelopeError",
    "EnvelopeMalformed",
    "EnvelopeTooLarge",
    "output_format",
    "parse_envelope",
    "render_call_result",
    "render_envelope",
]

MAX_ENVELOPE_BYTES = 1_048_576
MAX_DEPTH = 20

_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "timed_out", "cancelled", "rejected"}
)
_CHILD_TAGS: frozenset[str] = frozenset(
    {"STATUS", "TOOL", "CORRELATION", "RESULT", "ERROR", "EVIDENCE"}
)
_CHILD_ORDER: tuple[str, ...] = ("STATUS", "TOOL", "CORRELATION", "RESULT", "ERROR", "EVIDENCE")
_LEAF_TAGS: frozenset[str] = frozenset(
    {"STATUS", "TOOL", "CORRELATION", "RESULT", "ERROR"}
)
_CORRELATION_ORDER: tuple[str, ...] = ("phase", "step", "worker", "attempt")
_ERROR_ATTR_ORDER: tuple[str, ...] = ("code", "category", "retryable", "side_effects")
_ERROR_CATEGORIES: frozenset[str] = frozenset({"retryable", "needs-fix", "hitl-blocker"})
_ERROR_RETRYABLE: frozenset[str] = frozenset({"true", "false"})
_ERROR_SIDE_EFFECTS: frozenset[str] = frozenset(
    {"none", "applied", "not-applied", "unknown"}
)
_FORBIDDEN_MARKERS: tuple[str, ...] = tuple(
    chr(60) + marker for marker in ("!doctype", "!entity", "![")
)


class EnvelopeError(ValueError):
    """Base error for envelope rendering/parsing failures."""


class EnvelopeTooLarge(EnvelopeError):
    """Envelope exceeds MAX_ENVELOPE_BYTES."""


class EnvelopeMalformed(EnvelopeError):
    """Envelope is not well-formed or violates the strict shape."""


def _attrs(pairs: list[tuple[str, str]]) -> str:
    return "".join(" " + name + "=" + quoteattr(value) for name, value in pairs if value != "")


def _ordered(values: dict[str, str], order: tuple[str, ...]) -> list[tuple[str, str]]:
    unknown = [key for key in values if key not in order]
    if unknown:
        raise ValueError("unknown attribute name: " + repr(unknown[0]))
    return [(k, values[k]) for k in order if values.get(k)]


def render_envelope(
    *,
    tool_name: str,
    owner: str = "",
    status: str,
    result: str | None = None,
    error: dict[str, str] | None = None,
    correlation: dict[str, str] | None = None,
    evidence: list[tuple[str, str]] | None = None,
) -> str:
    if status not in _STATUSES:
        raise ValueError("invalid status: " + repr(status))
    if status == "succeeded" and error is not None:
        raise ValueError("error must not be supplied when status is succeeded")
    if status != "succeeded" and not error:
        raise ValueError("error is required when status is not succeeded")
    if error:
        category = error.get("category", "")
        if category and category not in _ERROR_CATEGORIES:
            raise ValueError("invalid error category: " + repr(category))
        retryable = error.get("retryable", "")
        if retryable and retryable not in _ERROR_RETRYABLE:
            raise ValueError("invalid error retryable: " + repr(retryable))
        side_effects = error.get("side_effects", "")
        if side_effects and side_effects not in _ERROR_SIDE_EFFECTS:
            raise ValueError("invalid error side_effects: " + repr(side_effects))
    lines: list[str] = []
    lines.append("<TOOL_ENVELOPE version=\"1\">")
    lines.append("  <STATUS>" + escape(status) + "</STATUS>")
    lines.append("  <TOOL" + _attrs([("name", tool_name), ("owner", owner)]) + "/>")
    if correlation:
        pairs = _ordered(correlation, _CORRELATION_ORDER)
        if pairs:
            lines.append("  <CORRELATION" + _attrs(pairs) + "/>")
    if result is not None:
        lines.append("  <RESULT>" + escape(result) + "</RESULT>")
    if error:
        error_attrs = {k: v for k, v in error.items() if k != "message"}
        message = error.get("message", "")
        lines.append(
            "  <ERROR" + _attrs(_ordered(error_attrs, _ERROR_ATTR_ORDER)) + ">"
            + escape(message) + "</ERROR>"
        )
    if evidence:
        lines.append("  <EVIDENCE>")
        lines.extend("    <ITEM" + _attrs([("kind", kind), ("ref", ref)]) + "/>" for kind, ref in evidence)
        lines.append("  </EVIDENCE>")
    lines.append("</TOOL_ENVELOPE>")
    rendered = "\n".join(lines)
    if len(rendered.encode("utf-8")) > MAX_ENVELOPE_BYTES:
        raise EnvelopeTooLarge("envelope exceeds MAX_ENVELOPE_BYTES")
    return rendered


def _max_depth(root: ET.Element) -> int:
    """Levels in the tree under ``root``, counted no further than ``MAX_DEPTH + 1``."""
    level = [root]
    # The first depth whose next level is empty; `level` moves one level down per step.
    return next((depth for depth in range(1, MAX_DEPTH + 1) if not (level := [c for e in level for c in e])), MAX_DEPTH + 1)


def _require_leaf(elem: ET.Element) -> None:
    if len(elem):
        raise EnvelopeMalformed("unexpected child element in " + elem.tag)


def _require_blank_container_text(elem: ET.Element) -> None:
    if elem.text and elem.text.strip():
        raise EnvelopeMalformed("unexpected text in " + elem.tag)
    if elem.tail and elem.tail.strip():
        raise EnvelopeMalformed("unexpected text after " + elem.tag)


def _envelope_children(root: ET.Element) -> dict[str, ET.Element]:
    """The root's children by tag: known, unique, in ``_CHILD_ORDER`` and without trailing text."""
    seen: dict[str, ET.Element] = {}

    def admit(child: ET.Element) -> None:
        if child.tag not in _CHILD_TAGS:
            raise EnvelopeMalformed("unknown child element: " + child.tag)
        if child.tag in seen:
            raise EnvelopeMalformed("duplicate child element: " + child.tag)
        if seen and _CHILD_ORDER.index(child.tag) <= _CHILD_ORDER.index(next(reversed(seen))):
            raise EnvelopeMalformed("child element out of order: " + child.tag)
        if child.tail and child.tail.strip():
            raise EnvelopeMalformed("unexpected text after " + child.tag)
        seen[child.tag] = child

    kernel.each(admit, root)
    return seen


def _evidence_item(item: ET.Element) -> dict[str, str]:
    if item.tag != "ITEM":
        raise EnvelopeMalformed("unknown EVIDENCE child: " + item.tag)
    _require_leaf(item)
    _require_blank_container_text(item)
    return {"kind": item.get("kind", ""), "ref": item.get("ref", "")}


def parse_envelope(xml_text: str) -> dict[str, object]:
    if not isinstance(xml_text, str) or not xml_text.strip():
        raise EnvelopeMalformed("envelope must be a non-empty string")
    try:
        raw = xml_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise EnvelopeMalformed("envelope is not encodable as UTF-8") from exc
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise EnvelopeTooLarge("envelope exceeds MAX_ENVELOPE_BYTES")
    lowered = xml_text.lower()
    if any(marker in lowered for marker in _FORBIDDEN_MARKERS):
        raise EnvelopeMalformed("forbidden markup in envelope")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise EnvelopeMalformed("envelope is not well-formed XML") from exc
    if root.tag != "TOOL_ENVELOPE":
        raise EnvelopeMalformed("root element must be TOOL_ENVELOPE")
    if root.get("version") != "1":
        raise EnvelopeMalformed("unsupported envelope version")
    if _max_depth(root) > MAX_DEPTH:
        raise EnvelopeMalformed("envelope exceeds MAX_DEPTH")
    if root.text and root.text.strip():
        raise EnvelopeMalformed("unexpected text in TOOL_ENVELOPE")
    seen = _envelope_children(root)
    if "STATUS" not in seen or "TOOL" not in seen:
        raise EnvelopeMalformed("envelope requires STATUS and TOOL")
    kernel.each(_require_leaf, (seen[tag] for tag in _LEAF_TAGS if tag in seen))
    kernel.each(_require_blank_container_text, (seen[tag] for tag in ("TOOL", "CORRELATION") if tag in seen))
    status = (seen["STATUS"].text or "").strip()
    if status not in _STATUSES:
        raise EnvelopeMalformed("invalid status: " + repr(status))
    error_elem = seen.get("ERROR")
    if status == "succeeded" and error_elem is not None:
        raise EnvelopeMalformed("ERROR is forbidden when status is succeeded")
    if status != "succeeded" and error_elem is None:
        raise EnvelopeMalformed("ERROR is required when status is not succeeded")
    evidence_elem = seen.get("EVIDENCE")
    evidence: list[dict[str, str]] = []
    if evidence_elem is not None:
        _require_blank_container_text(evidence_elem)
        evidence = [_evidence_item(item) for item in evidence_elem]
    result_elem = seen.get("RESULT")
    result_text: str | None = (result_elem.text or "") if result_elem is not None else None
    error_dict: dict[str, str] | None = None
    if error_elem is not None:
        error_dict = dict(error_elem.attrib)
        error_dict["message"] = error_elem.text or ""
    correlation_elem = seen.get("CORRELATION")
    tool_elem = seen["TOOL"]
    return {
        "status": status,
        "tool": {"name": tool_elem.get("name", ""), "owner": tool_elem.get("owner", "")},
        "correlation": dict(correlation_elem.attrib) if correlation_elem is not None else {},
        "result": result_text,
        "error": error_dict,
        "evidence": evidence,
    }


OUTPUT_FORMATS: frozenset[str] = frozenset({"json", "xml"})

# Registry call state -> (envelope status, error category, retryable, side_effects).
_STATE_MAP: dict[str, tuple[str, str, str, str]] = {
    "TIMEOUT": ("timed_out", "retryable", "true", "unknown"),
    "INVALID_INPUT": ("rejected", "needs-fix", "false", "none"),
    "UNAUTHORIZED": ("rejected", "hitl-blocker", "false", "none"),
    "DEPENDENCY_UNAVAILABLE": ("failed", "retryable", "true", "unknown"),
}
_OK_STATES: frozenset[str] = frozenset({"SUCCESS", "PARTIAL_SUCCESS"})


AGENT_OUTPUT_FORMAT = "xml"  # the default of the agent-facing call path (scripts/swarm_tool.py); the registry CLI stays json


def output_format(explicit: str | None = None, env: Mapping[str, str] | None = None, *, default: str = "json") -> str:
    """Resolve the tool output format: an explicit value wins over `SWARM_TOOL_OUTPUT_FORMAT`, which wins over `default`.

    An unknown value raises ValueError instead of silently falling back, so a typo cannot change the wire format.
    """
    import os

    source = env if env is not None else os.environ
    value = explicit if explicit else source.get("SWARM_TOOL_OUTPUT_FORMAT", "") or default
    value = value.strip().lower()
    if value not in OUTPUT_FORMATS:
        raise ValueError("invalid output format: " + repr(value) + " (expected json or xml)")
    return value


def render_call_result(
    name: str,
    caller: str,
    result: Mapping[str, object],
    *,
    correlation_id: str = "",
) -> str:
    """Render one registry call result (the dict `tool_registry.call_tool` returns) as a TOOL_ENVELOPE.

    One adapter derives the envelope from the existing JSON result, so no tool body changes. SUCCESS and
    PARTIAL_SUCCESS are `succeeded` with the canonical JSON in RESULT (an `output_withheld` PARTIAL_SUCCESS keeps its
    routing fields); every other state maps to a failure status with the structured ERROR taxonomy. A result whose
    envelope would exceed MAX_ENVELOPE_BYTES is withheld, never truncated.
    """
    state = result.get("state")
    state_text = state if isinstance(state, str) and state else "DEPENDENCY_UNAVAILABLE"
    evidence: list[tuple[str, str]] = [("caller", caller)]
    if correlation_id:
        evidence.append(("correlation", correlation_id))
    if state_text in _OK_STATES:
        try:
            body = json.dumps(dict(result), sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            return render_envelope(
                tool_name=name,
                owner=caller,
                status="failed",
                error={
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "category": "retryable",
                    "retryable": "true",
                    "side_effects": "unknown",
                    "message": "result is not JSON-serializable (" + type(exc).__name__ + ")",
                },
                evidence=evidence,
            )
        try:
            return render_envelope(
                tool_name=name, owner=caller, status="succeeded", result=body, evidence=evidence
            )
        except EnvelopeTooLarge:
            withheld = {
                "state": "PARTIAL_SUCCESS",
                "completed_fraction": 0.0,
                "output_withheld": True,
                "output_bytes": len(body.encode("utf-8")),
                "limit_bytes": MAX_ENVELOPE_BYTES,
                "message": "result exceeds the envelope limit; narrow the input",
            }
            return render_envelope(
                tool_name=name,
                owner=caller,
                status="succeeded",
                result=json.dumps(withheld, sort_keys=True, separators=(",", ":")),
                evidence=evidence,
            )
    status, category, retryable, side_effects = _STATE_MAP.get(
        state_text, ("failed", "needs-fix", "false", "unknown")
    )
    message = result.get("message")
    error: dict[str, str] = {
        "code": state_text,
        "category": category,
        "retryable": retryable,
        "side_effects": side_effects,
        "message": message if isinstance(message, str) else "",
    }
    # The failure's own fields (`field`, `reason`, `target`, ...) are what lets an agent correct the call, and the ERROR
    # taxonomy has no place for them: RESULT carries the whole result, so no field is lost between formats.
    try:
        payload: str | None = json.dumps(dict(result), sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        payload = None  # not serializable: the structured error alone still says what failed
    try:
        return render_envelope(tool_name=name, owner=caller, status=status, result=payload, error=error, evidence=evidence)
    except EnvelopeTooLarge:
        return render_envelope(
            tool_name=name,
            owner=caller,
            status=status,
            error={**error, "message": "error message exceeds the envelope limit; narrow the input"},
            evidence=evidence,
        )
