"""A06 frontend checks: pure analysis of heading, image, control, tab-order, bundle, prop, and target records.

Every input comes from the payload. Nothing reads the DOM, the filesystem, the network, or the clock.
Tools:
  fe_heading_sequence_check  heading level order and skipped levels
  fe_alt_text_check          image alt presence, emptiness, generic values, decorative conflicts
  fe_form_label_check        visible form controls without an accessible name
  fe_tab_order_check         positive tabindex use and focus-order inversions
  fe_bundle_budget_check     bundle bytes against a budget and against a baseline regression
  fe_prop_type_coverage      share of component props with a concrete declared type
  fe_target_size_check       interactive targets below the minimum CSS-pixel size
  fe_token_literal_scan      raw colour and spacing literals that are not design-token references
  fe_state_parity_check      implemented states against ux.spec states, exact per screen
  fe_cwv_budget_check        Core Web Vitals and Lighthouse scores against thresholds
  fe_client_security_scan    XSS sinks, inline scripts, assets without SRI, PII keys in web storage
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from functools import reduce
from itertools import accumulate, chain
from typing import Any

from swarm.continuum import kernel
from swarm.tools.support import respond

GENERIC_ALT = frozenset({"image", "img", "photo", "picture", "icon", "graphic", "untitled"})
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")
UNTYPED = frozenset({"", "any", "unknown"})


def _invalid(field: str, message: str) -> dict[str, Any]:
    return {"state": "INVALID_INPUT", "field": field, "message": message}


def _duplicate(values: Iterable[object]) -> object:
    """Return the first value that appears twice, or None."""
    seen: set[object] = set()

    def repeats(value: object) -> bool:
        if value in seen:
            return True
        seen.add(value)
        return False

    return next(filter(repeats, values), None)


def fe_heading_sequence_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Heading levels must start at h1 and never descend more than one level at a time."""

    def work() -> dict[str, Any]:
        levels = payload["levels"]
        first_ok = levels[0] == 1
        skips = [i for i in range(1, len(levels)) if levels[i] - levels[i - 1] > 1]
        return {
            "state": "SUCCESS",
            "heading_count": len(levels),
            "first_level_ok": first_ok,
            "skip_count": len(skips),
            "skip_indexes": skips,
            "sequence_ok": first_ok and not skips,
        }

    return respond(payload, work)


def _alt_fault(image: dict[str, Any]) -> str | None:
    """What is wrong with one image's alt text: decorative_conflict, missing, empty, generic, or None."""
    alt = image["alt"].strip()
    if image["decorative"]:
        return "decorative_conflict" if image["has_alt"] and alt else None
    if not image["has_alt"]:
        return "missing"
    if not alt:
        return "empty"
    if alt.lower() in GENERIC_ALT or alt.lower().endswith(IMAGE_SUFFIXES):
        return "generic"
    return None


def fe_alt_text_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Non-decorative images need meaningful alt text; decorative images must not carry any."""

    def work() -> dict[str, Any]:
        images = payload["images"]
        dup = _duplicate(image["id"] for image in images)
        if dup is not None:
            return _invalid("images", f"duplicate image id {dup!r}")
        faults = [(image["id"], fault) for image in images if (fault := _alt_fault(image)) is not None]
        counts = Counter(fault for _, fault in faults)
        flagged = [image_id for image_id, _ in faults]
        return {
            "state": "SUCCESS",
            "image_count": len(images),
            "checked_count": sum(1 for image in images if not image["decorative"]),
            "missing_count": counts["missing"],
            "empty_count": counts["empty"],
            "generic_count": counts["generic"],
            "decorative_conflict_count": counts["decorative_conflict"],
            "flagged_ids": flagged,
            "alt_ok": not flagged,
        }

    return respond(payload, work)


def fe_form_label_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Every control except type hidden needs a label, a non-blank aria-label, or an aria-labelledby reference."""

    def work() -> dict[str, Any]:
        controls = payload["controls"]
        dup = _duplicate(control["id"] for control in controls)
        if dup is not None:
            return _invalid("controls", f"duplicate control id {dup!r}")
        visible = [control for control in controls if control["type"] != "hidden"]
        unlabeled = [
            control["id"]
            for control in visible
            if not (control["has_label"] or control["aria_label"].strip() or control["aria_labelledby"])
        ]
        return {
            "state": "SUCCESS",
            "control_count": len(controls),
            "checked_count": len(visible),
            "hidden_skipped_count": len(controls) - len(visible),
            "unlabeled_count": len(unlabeled),
            "unlabeled_ids": unlabeled,
            "labels_ok": not unlabeled,
        }

    return respond(payload, work)


def fe_tab_order_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Positive tabindex values override DOM order; count them and the resulting focus-order inversions."""

    def work() -> dict[str, Any]:
        elements = payload["elements"]
        dup = _duplicate(element["id"] for element in elements)
        if dup is not None:
            return _invalid("elements", f"duplicate element id {dup!r}")
        positive = [element for element in elements if element["tabindex"] > 0]
        values = [element["tabindex"] for element in positive]
        inversions = sum(
            1 for i in range(len(values)) for j in range(i + 1, len(values)) if values[i] > values[j]
        )
        return {
            "state": "SUCCESS",
            "element_count": len(elements),
            "focusable_count": sum(1 for element in elements if element["tabindex"] >= 0),
            "positive_count": len(positive),
            "positive_ids": [element["id"] for element in positive],
            "inversion_count": inversions,
            "order_ok": not positive,
        }

    return respond(payload, work)


def fe_bundle_budget_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Total bundle bytes must fit the budget and must not grow past the regression limit over a baseline."""

    def work() -> dict[str, Any]:
        chunks = payload["chunks"]
        dup = _duplicate(chunk["name"] for chunk in chunks)
        if dup is not None:
            return _invalid("chunks", f"duplicate chunk name {dup!r}")
        total = sum(chunk["bytes"] for chunk in chunks)
        budget = payload["budget_bytes"]
        baseline = payload.get("baseline_bytes")
        limit = payload.get("regression_limit_pct", 5)
        checked = baseline is not None
        regression = round((total - baseline) * 100 / baseline, 2) if checked else 0.0
        breach = checked and regression > limit
        return {
            "state": "SUCCESS",
            "total_bytes": total,
            "headroom_bytes": budget - total,
            "utilization_pct": round(total * 100 / budget, 2),
            "over_budget": total > budget,
            "largest_chunk": max(chunks, key=lambda chunk: chunk["bytes"])["name"],
            "regression_checked": checked,
            "regression_pct": regression,
            "regression_breach": breach,
            "budget_ok": total <= budget and not breach,
        }

    return respond(payload, work)


def fe_prop_type_coverage(payload: dict[str, Any]) -> dict[str, Any]:
    """Each component's props need a concrete declared type; untyped means blank, any, or unknown."""

    def work() -> dict[str, Any]:
        components = payload["components"]
        dup = _duplicate(component["name"] for component in components)
        if dup is not None:
            return _invalid("components", f"duplicate component name {dup!r}")
        min_ratio = payload.get("min_ratio", 1.0)
        repeated_prop = next(
            (
                (component["name"], dup_prop)
                for component in components
                if (dup_prop := _duplicate(prop["name"] for prop in component["props"])) is not None
            ),
            None,
        )
        if repeated_prop is not None:
            name, dup_prop = repeated_prop
            return _invalid("components", f"{name} repeats prop {dup_prop!r}")
        tallies = [
            (component["name"], len(component["props"]), sum(1 for prop in component["props"] if prop["declared_type"].strip() not in UNTYPED))
            for component in components
        ]
        total = sum(count for _, count, _ in tallies)
        typed = sum(good for _, _, good in tallies)
        failing = [name for name, count, good in tallies if (good / count if count else 1.0) < min_ratio]
        return {
            "state": "SUCCESS",
            "component_count": len(components),
            "prop_count": total,
            "typed_prop_count": typed,
            "coverage_ratio": round(typed / total, 4) if total else 1.0,
            "failing_components": failing,
            "components_ok": not failing,
        }

    return respond(payload, work)


def fe_target_size_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Interactive targets must be at least min_px wide and tall (WCAG 2.2 SC 2.5.8 default 24 CSS px)."""

    def work() -> dict[str, Any]:
        targets = payload["targets"]
        dup = _duplicate(target["id"] for target in targets)
        if dup is not None:
            return _invalid("targets", f"duplicate target id {dup!r}")
        minimum = payload.get("min_px", 24)
        small = [
            target["id"]
            for target in targets
            if target["width_px"] < minimum or target["height_px"] < minimum
        ]
        return {
            "state": "SUCCESS",
            "target_count": len(targets),
            "undersized_count": len(small),
            "undersized_ids": small,
            "size_ok": not small,
        }

    return respond(payload, work)


# ---------------------------------------------------------------- fe_token_literal_scan

DEFAULT_TOKEN_REFS = ("var(", "theme(", "token(", "$")
COLOR_FUNCTIONS = ("rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch", "color")
NAMED_COLORS = frozenset(
    "black white red green blue yellow orange purple pink gray grey silver maroon navy teal olive lime "
    "aqua fuchsia brown cyan magenta".split()
)
COLOR_PROPERTY_HINTS = ("color", "background", "border", "outline", "fill", "stroke", "shadow", "caret", "accent")
_HEX_RE = re.compile(r"#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{4}|[0-9a-fA-F]{3})(?![0-9a-zA-Z_-])")
_COLOR_FN_RE = re.compile(r"(?<![\w-])(?:" + "|".join(COLOR_FUNCTIONS) + r")\(", re.IGNORECASE)
_LENGTH_RE = re.compile(r"(?<![\w.#-])(-?\d*\.?\d+)(px|rem|em|pt|vw|vh|ch)(?![\w-])", re.IGNORECASE)
_WORD_RE = re.compile(r"(?<![\w$#-])([a-zA-Z]+)(?![\w(-])")
_QUOTED_RE = re.compile(r"\"[^\"]*\"|'[^']*'")


def _group_end(value: str, start: int) -> int:
    """Index just past the ")" closing a group opened right before ``start``; the end of the value if it never closes."""
    depths = accumulate(((value[j] == "(") - (value[j] == ")") for j in range(start, len(value))), initial=1)
    return next((end for end, depth in enumerate(depths, start) if depth == 0), len(value))


def _strip_function_calls(value: str, prefix: str) -> str:
    """Remove every balanced ``prefix ... )`` group (an unbalanced group runs to the end of the value)."""
    lowered = value.lower()
    needle = prefix.lower()
    out: list[str] = []

    def scan(i: int) -> int | kernel.Land[str]:
        if i >= len(value):
            return kernel.Land("".join(out))
        at = lowered.find(needle, i)
        if at == -1:
            out.append(value[i:])
            return len(value)
        opened = at + len(needle)
        if at > 0 and (value[at - 1].isalnum() or value[at - 1] in "_-"):
            out.append(value[i:opened])
            return opened
        out.extend((value[i:at], " "))
        return _group_end(value, opened)

    return kernel.drive(scan, 0)


def _strip_token_ref(value: str, pattern: str) -> str:
    if pattern.endswith("("):
        return _strip_function_calls(value, pattern)
    return re.sub(re.escape(pattern) + r"[A-Za-z_][\w.-]*", " ", value)


def _strip_token_refs(value: str, patterns: Iterable[str]) -> str:
    return reduce(_strip_token_ref, patterns, _QUOTED_RE.sub(" ", _strip_function_calls(value, "url(")))


def _literals(prop: str, value: str) -> tuple[int, int]:
    """(colour literal count, spacing literal count) of a value that has had its token references removed."""
    colors = len(_HEX_RE.findall(value)) + len(_COLOR_FN_RE.findall(value))
    if any(hint in prop for hint in COLOR_PROPERTY_HINTS):
        colors += sum(1 for word in _WORD_RE.findall(value) if word.lower() in NAMED_COLORS)
    spacing = sum(1 for number, _unit in _LENGTH_RE.findall(value) if float(number) != 0.0)
    return colors, spacing


def fe_token_literal_scan(payload: dict[str, Any]) -> dict[str, Any]:
    """Colour and spacing values must be design-token references; hex, rgb(), hsl(), and non-zero px/rem/em are literals."""

    def work() -> dict[str, Any]:
        declarations = payload["declarations"]
        dup = _duplicate(item["id"] for item in declarations)
        if dup is not None:
            return _invalid("declarations", f"duplicate declaration id {dup!r}")
        patterns = payload.get("token_ref_patterns", DEFAULT_TOKEN_REFS)
        blank = next((p for p in patterns if not p.strip()), None)
        if blank is not None:
            return _invalid("token_ref_patterns", "a token reference pattern must not be blank")
        incomplete = next((item for item in declarations if not item["property"].strip() or not item["value"].strip()), None)
        if incomplete is not None:
            return _invalid("declarations", f"declaration {incomplete['id']!r} needs a property and a value")
        literals = [
            (item["id"], *_literals(item["property"].strip().lower(), _strip_token_refs(item["value"], patterns)))
            for item in declarations
        ]
        flagged = [declaration_id for declaration_id, colors, spacing in literals if colors or spacing]
        color_total = sum(colors for _, colors, _ in literals)
        spacing_total = sum(spacing for _, _, spacing in literals)
        return {
            "state": "SUCCESS",
            "declaration_count": len(declarations),
            "literal_count": color_total + spacing_total,
            "literal_ids": flagged,
            "by_kind": {"color": color_total, "spacing": spacing_total},
            "tokens_ok": not flagged,
        }

    return respond(payload, work)


# ---------------------------------------------------------------- fe_state_parity_check


def _state_list_fault(screen: dict[str, Any]) -> str | None:
    """Why a screen's spec or implemented state list is unusable, or None."""

    def fault(key: str) -> str | None:
        if any(not state.strip() for state in screen[key]):
            return f"{screen['id']} has a blank state in {key}"
        repeated = _duplicate(screen[key])
        if repeated is not None:
            return f"{screen['id']} repeats state {repeated!r} in {key}"
        return None

    return kernel.first(fault, ("spec_states", "implemented_states"))


def fe_state_parity_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Implemented states must equal ux.spec states exactly; dotted sub-states such as form.error are distinct states."""

    def work() -> dict[str, Any]:
        screens = payload["screens"]
        dup = _duplicate(screen["id"] for screen in screens)
        if dup is not None:
            return _invalid("screens", f"duplicate screen id {dup!r}")
        fault = kernel.first(_state_list_fault, screens)
        if fault is not None:
            return _invalid("screens", fault)
        states = [(screen["id"], set(screen["spec_states"]), set(screen["implemented_states"])) for screen in screens]
        missing = {screen_id: sorted(spec - built) for screen_id, spec, built in states if spec - built}
        extra = {screen_id: sorted(built - spec) for screen_id, spec, built in states if built - spec}
        return {
            "state": "SUCCESS",
            "screen_count": len(screens),
            "missing": dict(sorted(missing.items())),
            "extra": dict(sorted(extra.items())),
            "parity_ok": not missing and not extra,
        }

    return respond(payload, work)


# ---------------------------------------------------------------- fe_cwv_budget_check

CWV_LIMITS = {"lcp_s": 2.5, "inp_ms": 200, "cls": 0.1}
LIGHTHOUSE_MINIMUMS = {"perf": 90, "a11y": 100}


def fe_cwv_budget_check(payload: dict[str, Any]) -> dict[str, Any]:
    """Core Web Vitals must be at or under their limits and Lighthouse scores at or over their minimums (limit-equal passes)."""

    def work() -> dict[str, Any]:
        cwv = payload["cwv"]
        lighthouse = payload["lighthouse"]
        overrides = payload.get("thresholds", {})
        limits = {**CWV_LIMITS, **{k: overrides[k] for k in CWV_LIMITS if k in overrides}}
        minimums = dict(LIGHTHOUSE_MINIMUMS)
        minimums.update({key: overrides[f"{key}_min"] for key in ("perf", "a11y", "bp", "seo") if f"{key}_min" in overrides})
        unscored = next((key for key in ("bp", "seo") if key in minimums and key not in lighthouse), None)
        if unscored is not None:
            return _invalid("lighthouse", f"thresholds.{unscored}_min needs a lighthouse.{unscored} score")
        breaches: list[dict[str, Any]] = [
            {"metric": metric, "value": cwv[metric], "limit": limits[metric]}
            for metric in ("lcp_s", "inp_ms", "cls")
            if cwv[metric] > limits[metric]
        ]
        cwv_breaches = len(breaches)
        breaches.extend(
            {"metric": metric, "value": lighthouse[metric], "limit": minimums[metric]}
            for metric in ("perf", "a11y", "bp", "seo")
            if metric in minimums and lighthouse[metric] < minimums[metric]
        )
        return {
            "state": "SUCCESS",
            "breaches": breaches,
            "breach_count": len(breaches),
            "cwv_ok": cwv_breaches == 0,
            "lighthouse_ok": len(breaches) == cwv_breaches,
            "perf_ok": not breaches,
        }

    return respond(payload, work)


# ---------------------------------------------------------------- fe_client_security_scan

MAX_SECURITY_FINDINGS = 500
_COMMENT_STARTS = ("//", "/*", "*", "<!--")
_BLOCK_COMMENT_END = re.compile(r"\*/")
_HTML_COMMENT_END = re.compile(r"--!?>")  # browsers also close a comment on --!>
_LINE_RULES = (
    ("dangerous_html", re.compile(r"dangerouslySetInnerHTML|(?<![\w-])v-html(?![\w-])"), True),
    ("inner_html", re.compile(r"\.(?:inner|outer)HTML\s*(?:\+)?=(?!=)|\.insertAdjacentHTML\s*\("), True),
    ("eval", re.compile(r"(?<![\w.$])eval\s*\(|(?<![\w$])new\s+Function\s*\("), False),
    ("document_write", re.compile(r"\bdocument\s*\.\s*write(?:ln)?\s*\("), False),
)
_INLINE_HANDLER_RE = re.compile(r"""\son[a-z]{3,}\s*=\s*["']""")
_OPEN_TAG_RE = re.compile(r"<[A-Za-z][^<>]*>")
_TAG_RE = re.compile(r"<(script|link)\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
_EXECUTABLE_TYPES = ("", "module", "text/javascript", "application/javascript")
_STORAGE_SETITEM_RE = re.compile(r"""\b(?:localStorage|sessionStorage)\s*\.\s*setItem\s*\(\s*(["'`])([^"'`]+)\1""")
_STORAGE_INDEX_RE = re.compile(r"""\b(?:localStorage|sessionStorage)\s*\[\s*(["'`])([^"'`]+)\1\s*\]\s*=(?!=)""")
_STORAGE_PROP_RE = re.compile(r"\b(?:localStorage|sessionStorage)\s*\.\s*([A-Za-z_$][\w$]*)\s*=(?!=)")
_KEY_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
PII_WORDS = frozenset("email phone ssn dob birth address passport password passwd jwt iban".split())
PII_PAIRS = frozenset("creditcard cardnumber accesstoken refreshtoken idtoken authtoken".split())


def _pii_key(key: str) -> bool:
    words = [w.lower() for w in _KEY_WORD_RE.findall(key)]
    pairs = {a + b for a, b in zip(words, words[1:])}
    return bool(PII_WORDS & set(words) or PII_PAIRS & pairs)


def _attributes(tag: str) -> dict[str, str]:
    return {m.group(1).lower(): next(g for g in m.groups()[1:] if g is not None) for m in _ATTR_RE.finditer(tag)}


def _skip_comment(rest: str) -> str | kernel.Land[str]:
    """Drop one leading comment of a left-stripped line; land once none is left or the rest is all comment."""
    if not rest.startswith(_COMMENT_STARTS):
        return kernel.Land(rest)
    if rest.startswith("//"):
        return kernel.Land("")
    closer = _HTML_COMMENT_END if rest.startswith("<!--") else _BLOCK_COMMENT_END
    end = closer.search(rest, 2 if rest.startswith(("/*", "<!--")) else 0)
    if end is None:
        return kernel.Land("")
    return rest[end.end() :].lstrip()


def _code_part(line: str) -> str:
    """The part of a line after its leading comments: empty for a // line or a comment that does not close."""
    return kernel.drive(_skip_comment, line.lstrip())


def _line_kinds(code: str, window: str, sanitizers: tuple[str, ...]) -> list[str]:
    """Finding kinds of one line of code; ``window`` is the text searched for a sanitizer name."""
    kinds = [
        kind
        for kind, rule, sanitizable in _LINE_RULES
        if rule.search(code) and not (sanitizable and any(name in window for name in sanitizers))
    ]
    keys = chain(
        (m.group(2) for m in _STORAGE_SETITEM_RE.finditer(code)),
        (m.group(2) for m in _STORAGE_INDEX_RE.finditer(code)),
        (m.group(1) for m in _STORAGE_PROP_RE.finditer(code)),
    )
    if any(_pii_key(key) for key in keys):
        kinds.append("pii_storage")
    return kinds


def _inline_handler_line(text: str, lines: list[str], tag: re.Match[str]) -> int | None:
    """Line number of the tag's inline event handler, unless there is none or it sits in a leading comment."""
    handler = _INLINE_HANDLER_RE.search(tag.group(0))
    if handler is None:
        return None
    position = tag.start() + handler.start() + 1  # the "on" itself, not the whitespace before it
    number = text.count("\n", 0, position) + 1
    line = lines[number - 1]
    column = position - (text.rfind("\n", 0, position) + 1)
    return number if column >= len(line) - len(_code_part(line)) else None


def _asset_kind(tag: re.Match[str]) -> str | None:
    """Finding kind of a <script> or <link> tag, or None."""
    attrs = _attributes(tag.group(0))
    if tag.group(1).lower() == "script":
        source = attrs.get("src")
        if source is None:
            return "inline_script" if attrs.get("type", "").strip().lower() in _EXECUTABLE_TYPES else None
    else:
        source = attrs.get("href")
        if "stylesheet" not in attrs.get("rel", "").lower().split():
            return None
    external = source is not None and source.strip().lower().startswith(("http://", "https://", "//"))
    return "external_no_sri" if external and not attrs.get("integrity", "").strip() else None


def _scan_text(text: str, sanitizers: tuple[str, ...]) -> set[tuple[int, str]]:
    lines = text.splitlines()
    hits = {
        (number, kind)
        for number, line in enumerate(lines, 1)
        if (code := _code_part(line))
        for kind in _line_kinds(code, " ".join(lines[number - 1 : number + 2]), sanitizers)
    }
    hits.update(
        (number, "inline_handler")
        for tag in _OPEN_TAG_RE.finditer(text)
        if (number := _inline_handler_line(text, lines, tag)) is not None
    )
    hits.update(
        (text.count("\n", 0, tag.start()) + 1, kind)
        for tag in _TAG_RE.finditer(text)
        if (kind := _asset_kind(tag)) is not None
    )
    return hits


def fe_client_security_scan(payload: dict[str, Any]) -> dict[str, Any]:
    """Flag XSS sinks, inline scripts and handlers, external assets without integrity, and PII keys in web storage."""

    def work() -> dict[str, Any]:
        files = payload["files"]
        dup = _duplicate(item["id"] for item in files)
        if dup is not None:
            return _invalid("files", f"duplicate file id {dup!r}")
        names = tuple(payload.get("sanitizer_names", ()))
        if any(not name.strip() for name in names):
            return _invalid("sanitizer_names", "a sanitizer name must not be blank")
        findings: list[dict[str, Any]] = [
            {"id": item["id"], "kind": kind, "line": number}
            for item in files
            for number, kind in sorted(_scan_text(item["text"], names))
        ]
        by_kind = Counter(finding["kind"] for finding in findings)
        return {
            "state": "SUCCESS",
            "file_count": len(files),
            "findings": findings[:MAX_SECURITY_FINDINGS],
            "findings_truncated": len(findings) > MAX_SECURITY_FINDINGS,
            "by_kind": dict(sorted(by_kind.items())),
            "secure_ok": not findings,
        }

    return respond(payload, work)
