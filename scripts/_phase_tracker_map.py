#!/usr/bin/env python3
"""Generate the repo-only phase-to-tracker map at .planning/sync/phase-tracker-map.json.

The map names, for every phase in .planning/ROADMAP.md, where it would land in
external trackers. Linear/Notion IDs are always null: this is a repo-local
projection, not a sync. The graph id is the first ultrathink graph id found in
.planning/STATE.md (or null when there is none).

Exit codes: 0 written (or, with --check, the file matches the rendered output),
1 with --check when the file differs or is missing, 2 when an input is unreadable.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROADMAP = Path(".planning") / "ROADMAP.md"
STATE = Path(".planning") / "STATE.md"
OUTPUT = Path(".planning") / "sync" / "phase-tracker-map.json"

HEADING_RE = re.compile(
    r"^### (?:Phase )?(?P<key>\d+(?:\.\d+)*|SP-\d+|X\d+):\s*(?P<title>.*)$"
)
CHECKLIST_PHASE_RE = re.compile(r"^- \[[ x]\]\s+(?P<key>SP-\d+|X\d+):\s*(?P<title>.*)$")
GRAPH_RE = re.compile(r"ut-[a-z0-9]+-[a-f0-9]{6,}")
STATUS_PREFIX = "**Status:**"
ARTIFACT_PATTERNS = (
    ("plans", "*PLAN*.md"),
    ("summaries", "*SUMMARY*.md"),
    ("verifications", "*VERIFICATION*.md"),
)
ARTIFACT_ROOTS = (
    Path(".planning") / "milestones" / "v2.4-phases",
    Path(".planning") / "phases",
)


def sort_key(phase: str) -> tuple[int, tuple[int, ...]]:
    if phase.startswith("SP-"):
        return (1, (int(phase[3:]),))
    if phase.startswith("X"):
        return (2, (int(phase[1:]),))
    return (0, tuple(int(part) for part in phase.split(".")))


def dir_matches(name: str, key: str) -> bool:
    if name == key or name.startswith(key + "-"):
        return True
    return key.isdigit() and name.startswith(key.zfill(2) + "-")


def artifact_counts(root: Path, key: str) -> dict[str, int]:
    counts = {name: 0 for name, _ in ARTIFACT_PATTERNS}
    for relative in ARTIFACT_ROOTS:
        base = root / relative
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_dir() and dir_matches(entry.name, key):
                for name, pattern in ARTIFACT_PATTERNS:
                    counts[name] += len(list(entry.glob(pattern)))
    return counts


def roadmap_checked(v24_text: str, key: str) -> bool:
    alternatives = [re.escape(key)]
    if key.isdigit():
        alternatives.append(re.escape(key.zfill(2)))
    pattern = re.compile(
        r"^- \[[ x]\]\s+(?:Phase\s+)?(?:" + "|".join(alternatives) + r")(?![\d.])",
        re.MULTILINE,
    )
    return pattern.search(v24_text) is not None


def parse_phases(text: str) -> dict[str, dict[str, str | None]]:
    lines = text.splitlines()
    lines_by_key: dict[str, dict[str, str | None]] = {}
    for index, line in enumerate(lines):
        match = HEADING_RE.match(line)
        if not match:
            continue
        status: str | None = None
        for following in lines[index + 1 :]:
            if following.startswith("### "):
                break
            if following.startswith(STATUS_PREFIX):
                status = following[len(STATUS_PREFIX) :].strip()
                break
        lines_by_key[match.group("key")] = {
            "title": match.group("title").strip(),
            "status": status,
        }
    return lines_by_key


def build_map(root: Path, graph_id: str | None = None) -> dict:
    roadmap_text = (root / ROADMAP).read_text(encoding="utf-8")
    try:
        state_text = (root / STATE).read_text(encoding="utf-8")
    except OSError:
        state_text = ""
    graph_match = GRAPH_RE.search(state_text)
    latest_graph_id = graph_id or (graph_match.group(0) if graph_match else None)

    v24_start = 0
    for index, line in enumerate(roadmap_text.splitlines()):
        if line.startswith("### ") and "v2.4" in line:
            v24_start = index
            break
    v24_lines = roadmap_text.splitlines()[v24_start:]
    v24_text = "\n".join(v24_lines)

    phases = parse_phases(roadmap_text)
    for line in v24_lines:
        match = CHECKLIST_PHASE_RE.match(line)
        if match and match.group("key") not in phases:
            phases[match.group("key")] = {
                "title": match.group("title").strip(),
                "status": None,
            }

    entries = []
    for key in sorted(phases, key=sort_key):
        record = phases[key]
        entries.append(
            {
                "phase": key,
                "title": record["title"],
                "status": record["status"],
                "roadmap_checked": roadmap_checked(v24_text, key),
                "artifacts": artifact_counts(root, key),
                "linear_id": None,
                "notion_id": None,
                "graph_id": latest_graph_id,
            }
        )
    return {
        "generated_from": ".planning/ROADMAP.md",
        "latest_graph_id": latest_graph_id,
        "phases": entries,
    }


def render(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write (or, with --check, verify) .planning/sync/phase-tracker-map.json."
    )
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    parser.add_argument("--check", action="store_true", help="exit 1 if the map file differs from the rendered output")
    parser.add_argument("--graph-id", help="override the graph id recorded per phase (default: first ut- id in STATE.md)")
    args = parser.parse_args(argv)
    try:
        rendered = render(build_map(args.root, args.graph_id))
    except (OSError, UnicodeDecodeError) as exc:
        print(f"phase tracker map: cannot read inputs ({type(exc).__name__})", file=sys.stderr)
        return 2
    output_path = args.root / OUTPUT
    if args.check:
        try:
            current = output_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            current = None
        if current != rendered:
            print(f"phase tracker map: {OUTPUT} differs from the rendered output", file=sys.stderr)
            return 1
        print(f"phase tracker map: ok ({OUTPUT})")
        return 0
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        print(f"phase tracker map: cannot write {OUTPUT} ({exc.strerror})", file=sys.stderr)
        return 2
    print(f"phase tracker map: wrote {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
