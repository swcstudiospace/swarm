#!/usr/bin/env python3
"""Fail-open UserPromptSubmit hook: inject AgentSwarm orchestration on SDLC-shaped prompts.

classify() mirrors omp/src/hooks.ts classifyPrompt (D-10); tests/fixtures/classifier_prompts.json pins both.
Skips entirely inside headless swarm agent sessions (SWARM_CHILD=1)."""
from __future__ import annotations
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Prompts containing these (case-insensitive) are owned by other plugins or explicitly opt out.
NEGATIVE = ("/uplift", "/think", "explain only", "/all-in-one:")
# Uplift wrappers, mirrored from swarm/signal_detector.py UPLIFT_ROOT and omp/src/hooks.ts.
# classified_text() below extracts the <ORIGINAL> the way signal_detector/omp do, so the fallback
# classifies the user's own words instead of staying silent on wrapped prompts.
UPLIFT_ROOT = re.compile(r"^<(BUILD_PROMPT|FIX_PROMPT|RESEARCH_PROMPT|CHANGE_PROMPT|UPLIFTED_PROMPT|uplifted|ultrathink)\b", re.I | re.A)

# Tags the /swarm dispatch prompt so the hook never re-steers the swarm's own dispatch.
DISPATCH_MARKER = "[agent-swarm:dispatch]"

# re.ASCII: JavaScript's \b and \w are ASCII-only, so the omp classifier sees "fixé" as "fix" + "é"; without the
# flag Python's Unicode \b would not, and the two runtimes would disagree on accented prompts (D-10 parity).
QUESTION = re.compile(r"^(what|why|how|when|where|who|which|is|are|can|could|does|do|should|explain|describe)\b", re.I | re.A)
TRIVIAL = re.compile(r"\btypos?\b|^rename\b", re.I | re.A)
SDLC = re.compile(
    r"\b(build|implement|add|create|fix|refactor|migrate|deploy|release|ship|write tests?|set up|setup|integrate|scaffold|upgrade|orchestrate)\b",
    re.I | re.A,
)
GSD_AUTONOMOUS = re.compile(r"^\s*/gsd-autonomous(?:\s|$)", re.I | re.A)

ORIGINAL_OPEN = "<original"
ORIGINAL_CLOSE = "</original>"

_KNOWN_EXT = r"(?:ts|tsx|js|jsx|py|rs|md|json|toml|yaml|yml)"
_BARE_PATH = re.compile(r"[\w.-]+/[\w./-]*\.\w+|[\w.-]+\." + _KNOWN_EXT + r"\b", re.A)
_BACKTICK_SPAN = re.compile(r"`([^`]+)`")
_KNOWN_EXT_AT_END = re.compile(r"\." + _KNOWN_EXT + r"$", re.I | re.A)
_LINE_QUANTIFIER = re.compile(r"(\d+)\s*(?:lines?|loc)\b", re.I | re.A)

CONTEXT = """## AgentSwarm orchestration (mandatory)

This is SDLC work (prompts containing "orchestrate", "build", "implement" etc. trigger this): route through AgentSwarm.
Load skill `agent-swarm-orchestrate`.
Spawn subagent `a01-orchestrator` with the user request as the brief.
A01 plans and spawns a02–a30 by slug for parallel orchestrated execution.
Do not implement domain work in the parent session.
"""


def _index_of_ascii(text: str, needle: str, start: int = 0) -> int:
    """Forward ASCII case-insensitive index (parity with omp/src/hooks.ts indexOfAscii).

    One forward pass on the original string: a character matches only when its
    lowercase form has length 1, so U+0130 (lowercasing to two chars) can never
    shift indexes the way a lowercased copy of the whole prompt would.
    """
    n = len(needle)
    matched = 0
    for i in range(start, len(text)):
        low = text[i].lower()
        if len(low) == 1 and low == needle[matched]:
            matched += 1
            if matched == n:
                return i - n + 1
            continue
        matched = 1 if len(low) == 1 and low == needle[0] else 0
    return -1


def _is_ascii_ident_char(ch: str) -> bool:
    """True for one ASCII identifier character ([a-z0-9_]); multi-char lowercase is not a match."""
    low = ch.lower()
    return len(low) == 1 and (("a" <= low <= "z") or ("0" <= low <= "9") or low == "_")


def classified_text(prompt: str) -> str:
    """The user's own words: the unescaped <ORIGINAL> of an uplift XML prompt, else the prompt unchanged.

    Stdlib-only port of swarm/signal_detector.py extract_unescaped_original and
    omp/src/hooks.ts classifiedText: uplift-root gate, ASCII forward scan with an
    identifier-boundary check, entity decode with &amp; last (so &amp;lt; stays
    &lt;). Extraction failure returns the raw prompt; this never throws.
    """
    try:
        if not isinstance(prompt, str):
            return prompt
        t = prompt.strip()
        if not UPLIFT_ROOT.match(t):
            return prompt
        from_pos = 0
        while from_pos < len(t):
            open_idx = _index_of_ascii(t, ORIGINAL_OPEN, from_pos)
            if open_idx < 0:
                return prompt
            boundary_at = open_idx + len(ORIGINAL_OPEN)
            boundary = t[boundary_at] if boundary_at < len(t) else ""
            if boundary and _is_ascii_ident_char(boundary):
                from_pos = open_idx + len(ORIGINAL_OPEN)
                continue
            gt = t.find(">", open_idx)
            if gt < 0:
                return prompt
            close = _index_of_ascii(t, ORIGINAL_CLOSE, gt + 1)
            if close < 0:
                return prompt
            inner = t[gt + 1:close]
            return (
                inner.replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&quot;", '"')
                .replace("&apos;", "'")
                .replace("&amp;", "&")
            )
        return prompt
    except Exception:
        return prompt


def extract_prompt(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("prompt", "user_prompt"):
        if isinstance(payload.get(key), str):
            return payload[key]
    inputs = payload.get("inputs")
    if isinstance(inputs, dict) and isinstance(inputs.get("prompt"), str):
        return inputs["prompt"]
    return ""


def classify(prompt: str) -> bool:
    """True only for SDLC-shaped prompts (D-09): silent on empty, slash, system-reminder, opt-out tokens,
    the dispatch marker, questions/explanations and trivial edits.
    Thin delegate to swarm.signal_detector for parity (n8 plan). The fallback
    classifies classified_text(prompt), so a wrapped SDLC prompt engages.
    """
    try:
        text = classified_text(prompt)
    except Exception:
        text = prompt
    try:
        from swarm.signal_detector import classify as _sd_classify
        res = _sd_classify(text)
        return res == "sdlc"
    except Exception as exc:
        # fail-open fallback to original logic; the reason goes to stderr so a broken import is visible, not silent
        print(f"user_prompt_submit: swarm.signal_detector unavailable ({exc!r}); using fallback classifier", file=sys.stderr)
        trimmed = text.strip()
        low = trimmed.lower()
        if not trimmed or trimmed.startswith("/") or trimmed.startswith("<system-reminder"):
            return False
        if DISPATCH_MARKER in low or any(n in low for n in NEGATIVE):
            return False
        if trimmed.endswith("?") or QUESTION.search(trimmed) or TRIVIAL.search(trimmed):
            return False
        return SDLC.search(trimmed) is not None


def estimate_scope(text: str) -> dict:
    """Deterministic scope estimate (design 6.1): distinct path-like tokens and
    the maximum explicit line quantifier, else 0. Same algorithm as the TS copy."""
    files: set[str] = set()
    if isinstance(text, str):
        for span_match in _BACKTICK_SPAN.finditer(text):
            span = span_match.group(1).strip()
            if not span or any(ch.isspace() for ch in span):
                continue
            if "/" in span or _KNOWN_EXT_AT_END.search(span):
                files.add(span)
        for path_match in _BARE_PATH.finditer(text):
            files.add(path_match.group(0))
        lines = 0
        for line_match in _LINE_QUANTIFIER.finditer(text):
            lines = max(lines, int(line_match.group(1)))
        return {"files": len(files), "lines": lines}
    return {"files": 0, "lines": 0}


def classify_engagement(prompt: str, env: dict | None = None) -> dict:
    """Structured engagement decision: {decision, reason, pattern, scope}.

    Mirrors design 4.1 precedence on the classified text. This surface always
    takes the soft route for sdlc_match (design 6.3). The boolean classify()
    remains the oracle for the sdlc/no-sdlc rows: on disagreement the oracle
    wins and pattern degrades to NONE.
    """
    if env is None:
        env = os.environ
    try:
        text = classified_text(prompt)
    except Exception:
        text = prompt
    if not isinstance(text, str):
        return {"decision": "pass", "reason": "suppressed", "pattern": "NONE", "scope": None}
    try:
        swarm_child = env.get("SWARM_CHILD") == "1"
        swarm_agent = bool((env.get("SWARM_AGENT") or "").strip())
    except Exception:
        swarm_child, swarm_agent = False, False
    if swarm_child or swarm_agent:
        return {"decision": "pass", "reason": "suppressed", "pattern": "SESSION_SUPPRESSED", "scope": None}
    if GSD_AUTONOMOUS.search(text):
        return {"decision": "gsd_handoff", "reason": "gsd_autonomous", "pattern": "GSD_AUTONOMOUS", "scope": None}
    trimmed = text.strip()
    low = trimmed.lower()
    if not trimmed or trimmed.startswith("/") or trimmed.startswith("<system-reminder"):
        return {"decision": "pass", "reason": "suppressed", "pattern": "NONE", "scope": None}
    if DISPATCH_MARKER in low:
        return {"decision": "pass", "reason": "opt_out_or_dispatch", "pattern": "DISPATCH_MARKER", "scope": None}
    for token in NEGATIVE:
        if token in low:
            return {"decision": "pass", "reason": "opt_out_or_dispatch", "pattern": f"NEGATIVE:{token}", "scope": None}
    question_match = QUESTION.search(trimmed)
    trivial_match = TRIVIAL.search(trimmed)
    if trimmed.endswith("?") or question_match or trivial_match:
        if question_match:
            pattern = f"QUESTION:{question_match.group(1).lower()}"
        elif trivial_match:
            pattern = "TRIVIAL:rename" if trivial_match.group(0).lower().startswith("rename") else "TRIVIAL:typo"
        else:
            pattern = "QUESTION:?"
        return {"decision": "pass", "reason": "question_or_trivial", "pattern": pattern, "scope": None}
    sdlc_match = SDLC.search(trimmed)
    local_is_sdlc = sdlc_match is not None
    try:
        oracle_is_sdlc = classify(text)
    except Exception:
        oracle_is_sdlc = local_is_sdlc
    if oracle_is_sdlc != local_is_sdlc:
        # Oracle wins; the locally derived verb cannot be trusted for pattern.
        if oracle_is_sdlc:
            return {"decision": "engage_soft", "reason": "sdlc_match", "pattern": "NONE", "scope": estimate_scope(text)}
        return {"decision": "pass", "reason": "no_sdlc_match", "pattern": "NONE", "scope": None}
    if local_is_sdlc:
        return {
            "decision": "engage_soft",
            "reason": "sdlc_match",
            "pattern": f"SDLC:{sdlc_match.group(1).lower()}",
            "scope": estimate_scope(text),
        }
    return {"decision": "pass", "reason": "no_sdlc_match", "pattern": "NONE", "scope": None}


def _engagement_event_path(env: dict | None = None) -> Path:
    if env is None:
        env = os.environ
    swarm_dir = env.get("SWARM_DIR") if isinstance(env, dict) else os.environ.get("SWARM_DIR")
    if swarm_dir:
        return Path(swarm_dir) / "events.jsonl"
    return Path(__file__).resolve().parent.parent / ".swarm" / "events.jsonl"


def emit_engagement_event(engagement: dict, text: str, env: dict | None = None) -> None:
    """Append one swarm.engagement.v1 JSON line for a handled prompt (design 3).

    One attempt, fail-open: any sink error is noted on stderr and swallowed.
    Carries the sha256 of the classified text, never the raw prompt.
    """
    try:
        event: dict = {
            "schema": "swarm.engagement.v1",
            "event": "engagement.decision",
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "decision": engagement.get("decision", "pass"),
            "reason": engagement.get("reason", "no_sdlc_match"),
            "pattern": engagement.get("pattern") or "NONE",
            "prompt_hash": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }
        if event["reason"] == "sdlc_match" and engagement.get("scope") is not None:
            event["scope"] = engagement["scope"]
        path = _engagement_event_path(env)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
    except Exception as exc:
        print(f"user_prompt_submit: engagement event failed ({exc!r}); continuing without it", file=sys.stderr)


def main() -> int:
    try:
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            print("{}")
            return 0
        prompt = extract_prompt(payload)
        if os.environ.get("SWARM_DISABLED") == "1":
            # Operator kill switch (SWARM_DISABLED=1): no swarm context, no kickoff, no engagement
            # event (the decision was never made), same as omp's extension.
            print("{}")
            return 0
        engagement = classify_engagement(prompt, os.environ)
        # Event before printing output; SWARM_CHILD/SWARM_AGENT suppression is
        # itself a handled decision (pass/suppressed), unlike SWARM_DISABLED.
        try:
            text = classified_text(prompt)
        except Exception:
            text = prompt
        emit_engagement_event(engagement, text if isinstance(text, str) else "", os.environ)
        if engagement.get("decision") == "engage_soft":
            # Context only. The detached runner is started once by the all-in-one plugin
            # after Prompt Uplift finishes (src/swarm/kickoff.ts), not here in parallel.
            json.dump({"additionalContext": CONTEXT}, sys.stdout)
        else:
            print("{}")
    except Exception as exc:
        print(f"user_prompt_submit: {exc!r}; injecting nothing", file=sys.stderr)
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
