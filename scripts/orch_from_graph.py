#!/usr/bin/env python3
"""A01 — turn an Ultrathink graph summary into an orch_plan custom plan.

The summary is the Desk Lead export: graphId, nodes (id, kind, title, steps,
depends_on) and optional waves. This writes a plan orch_plan.py accepts as
``--pattern custom --plan <file> --graph-id <graphId>``.

Kind map (through agents.json, never an agent outside the thirty):

- understand → A02 ``req.spec``
- synthesize → A01 ``plan.decompose``
- critique → A09 ``review.code`` and A10 ``sec.threatmodel`` (one task each)
- decompose, generate, and refine → the owning implementer, or A03
  ``design.blueprint`` when no step names an owned file

refine is mapped like generate. Tasks are emitted in dependency order (stable
with the summary), because orch_plan indexes a dependency only after that task
has been created. A node stays one task unless it is a critique or its steps
name files owned by more than one agent. Steps that name no file stay on every
split. A step whose files belong to one agent stays whole on that agent. A step
that names two owners is rewritten so each agent is asked only for its own files.
Owned-file rules, first match:

- ``*.md`` → A15 docs
- ``*.sql`` or a ``migrations/`` path → A07 data
- ``*.sol``, ``foundry.toml``, ``hardhat.config.*``, or a JSON ABI (``*.abi.json``, or a ``.json`` under an ``abi/`` directory other than an OpenAPI, Swagger, AsyncAPI or schema descriptor) inside ``contracts/`` → A26
  smart contracts (API descriptors such as ``contracts/openapi.yaml`` and ``contracts/abi/openapi.json``, and ``.ts``/``.py`` files under ``contracts/``, keep their existing owner)
  Vyper (``*.vy``) has no owner: A26's required checks are Solidity-only and fail on Vyper source, so a Vyper step falls to the default design owner
- anything under a ``web3/`` or ``wagmi/`` directory, or a script (``.ts`` ``.tsx`` ``.js`` ``.jsx``) under ``wallet/`` → A29 dapp and wallet
- ``kustomization.yaml``, or a ``.json``/``.yaml``/``.yml`` file under ``charts/``, ``helm/``, ``k8s/``, ``kubernetes/``,
  ``manifests/`` or ``overlays/`` that is not under a components, frontend or ui directory → A22 GitOps
- a ``Dockerfile`` or ``Dockerfile.<variant>`` (not ``dockerfile_lint.py``) → A11 build and IaC (A18 is report-only and never edits a Dockerfile)
- ``asyncapi.<yaml|yml|json|ts|js>`` or ``serverless.<yaml|yml|json|ts|js>`` → A19 event-driven
- ``catalog-info.yaml`` → A17 platform
- ``*.tsx`` / ``*.jsx`` / ``*.css`` or a components, frontend or ui directory → A06
- ``infra/``, ``.github/workflows/``, ``*.tf``, ``*.sh`` → A11
- ``*.py`` ``*.go`` ``*.rs`` ``*.ts`` ``*.js`` ``*.toml`` ``*.yml`` ``*.yaml`` → A05

Implementation agents (A05, A06, A07, A11, A17, A19, A22, A26, A29) are medium risk with review and
quality gates. Every other agent is low risk with a review gate. The plan
records ``summary_sha256`` of the summary file's raw bytes.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from functools import reduce
from heapq import heapify, heappop, heappush
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.manifest import load_manifest  # noqa: E402
from swarm.script_base import AgentScript, check_task_id  # noqa: E402
from swarm.substrate_tee import is_graph_id  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

_FILE = re.compile(
    r"(?<![\w@./-])"
    r"((?:[\w.-]+/)*(?:[\w.-]+\.(?:py|ts|tsx|js|jsx|go|rs|sql|md|sh|yml|yaml|toml|tf|css|html|json|sol|vy)"
    r"|Dockerfile(?:[.-][\w-]+)*))"
    r"(?![\w.-])"
)
_DESIGN_KINDS = frozenset({"decompose", "generate", "refine"})
_SINGLE = {
    "understand": ("A02", "req.spec"),
    "synthesize": ("A01", "plan.decompose"),
}
_CRITIQUE = (("A09", "review.code"), ("A10", "sec.threatmodel"))
_DESIGN_DEFAULT = ("A03", "design.blueprint")
_OWNER_CAPABILITY = {
    "A05": "code.backend",
    "A06": "code.frontend",
    "A07": "data.migration",
    "A11": "iac.change",
    "A15": "docs.bundle",
    "A17": "platform.catalog",
    "A19": "event.topology",
    "A22": "gitops.manifest",
    "A26": "web3.contract",
    "A29": "dapp.wallet",
}
_MEDIUM = frozenset({"A05", "A06", "A07", "A11", "A17", "A19", "A22", "A26", "A29"})
_UI_DIRS = frozenset({"components", "frontend", "ui"})
_WEB3_DIRS = frozenset({"web3", "wagmi"})
_CLUSTER_DIRS = frozenset({"charts", "helm", "k8s", "kubernetes", "manifests", "overlays"})
_CLUSTER_FILES = frozenset({"kustomization.yaml", "kustomization.yml"})
_CATALOG_FILES = frozenset({"catalog-info.yaml", "catalog-info.yml"})
# A domain directory claims only what the old routes did not own: data files (a `.ts` in `contracts/` is an API
# contract, a `.tsx` in `components/overlays/` is UI), and in `wallet/` script files only (a fintech wallet service
# is not a dapp). A Dockerfile is the whole base name, so `dockerfile_lint.py` stays code; asyncapi/serverless are
# the config files, so `serverless.test.ts` stays a test.
_DATA_EXT = (".json", ".yaml", ".yml")
_SCRIPT_EXT = (".ts", ".tsx", ".js", ".jsx")
_DOCKERFILE = re.compile(r"dockerfile(?:[.-][\w-]+)*")
_SOURCE_EXT = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".sh", ".sql", ".yaml", ".yml", ".toml", ".tf", ".css",
               ".html", ".json", ".sol", ".vy")
_EVENT_CONFIG = re.compile(r"(?:asyncapi|serverless)\.(?:ya?ml|json|ts|js)")
# JSON API descriptors (OpenAPI, Swagger, AsyncAPI, schema) are not ABIs, even under an abi/ directory.
_API_DESCRIPTOR = re.compile(r"(?:openapi|swagger|asyncapi|api|schema)(?:[.-][\w.-]*)?\.json")
# orch_plan stores "{prefix}-{id}". The default prefix is "T" + 4 hex + "-"
# (6 characters). A collision fallback uses 6 hex (8 characters); the default
# is what a fresh plan gets. A split appends "-aNN" (4). check_task_id allows
# 128, so a node id has 118 characters left. A longer id converts and then
# AgentScript rejects the stored id before the assigned agent can run.
_PLANNER_PREFIX_CHARS = 6
_OWNER_SUFFIX_CHARS = 4
_MAX_NODE_ID = 128 - _PLANNER_PREFIX_CHARS - _OWNER_SUFFIX_CHARS


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _owner(path: str) -> str | None:
    lower = path.lower()
    base = lower.rsplit("/", 1)[-1]
    parts = lower.split("/")
    dirs = parts[:-1]
    if base.endswith(".md"):
        return "A15"
    if base.endswith(".sql") or "migrations" in dirs:
        return "A07"
    if (base.endswith(".sol") or base == "foundry.toml" or base.startswith("hardhat.config.")
            or ("contracts" in dirs and base.endswith(".json") and (base.endswith(".abi.json")
                or ("abi" in dirs and not _API_DESCRIPTOR.fullmatch(base))))):
        return "A26"
    if any(part in _WEB3_DIRS for part in dirs) or ("wallet" in dirs and base.endswith(_SCRIPT_EXT)):
        return "A29"
    if base in _CLUSTER_FILES or (base.endswith(_DATA_EXT) and any(part in _CLUSTER_DIRS for part in dirs)
                                  and not any(part in _UI_DIRS for part in dirs)):
        return "A22"
    if _DOCKERFILE.fullmatch(base) and not base.endswith(_SOURCE_EXT):
        return "A11"
    if _EVENT_CONFIG.fullmatch(base):
        return "A19"
    if base in _CATALOG_FILES:
        return "A17"
    if base.endswith((".tsx", ".jsx", ".css")) or any(part in _UI_DIRS for part in dirs):
        return "A06"
    if "infra" in dirs or ".github" in dirs or base.endswith((".tf", ".sh")):
        return "A11"
    if base.endswith((".py", ".go", ".rs", ".ts", ".js", ".toml", ".yml", ".yaml")):
        return "A05"
    return None


def _files(step: str) -> list[tuple[str, str]]:
    return [(path, agent) for path in dict.fromkeys(_FILE.findall(step)) if (agent := _owner(path)) is not None]


def _read_summary(path: Path) -> tuple[dict, str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"cannot read summary {path}: {exc.strerror or exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"summary is not UTF-8: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"summary is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.E_INPUT, "summary must be a JSON object")
    return data, hashlib.sha256(raw).hexdigest()


def _nodes(data: dict) -> list[dict]:
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise SwarmError(ErrorCode.E_INPUT, "summary nodes must be a non-empty list")
    seen: set[str] = set()

    def check_node(node: object) -> None:
        if not isinstance(node, dict):
            raise SwarmError(ErrorCode.E_INPUT, "each node must be an object")
        node_id = node.get("id")
        if not isinstance(node_id, str):
            raise SwarmError(ErrorCode.E_INPUT, f"invalid node id {node_id!r}")
        check_task_id(node_id, "node id")
        if len(node_id) > _MAX_NODE_ID:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"node id {node_id!r} is {len(node_id)} characters; at most {_MAX_NODE_ID} "
                "so the planner prefix and an owner suffix still fit in 128",
            )
        if node_id in seen:
            raise SwarmError(ErrorCode.E_INPUT, f"duplicate node id {node_id}")
        seen.add(node_id)
        kind = node.get("kind")
        known = isinstance(kind, str) and (kind in _SINGLE or kind in _DESIGN_KINDS or kind == "critique")
        if not known:
            raise SwarmError(ErrorCode.E_INPUT, f"unknown kind {kind!r} on {node_id}")
        title = node.get("title")
        if not isinstance(title, str) or not title.strip():
            raise SwarmError(ErrorCode.E_INPUT, f"node {node_id} needs a title")
        steps = node.get("steps")
        if not isinstance(steps, list) or not all(isinstance(step, str) for step in steps):
            raise SwarmError(ErrorCode.E_INPUT, f"node {node_id} steps must be a list of strings")
        deps = node.get("depends_on")
        if not isinstance(deps, list) or not all(isinstance(dep, str) for dep in deps):
            raise SwarmError(ErrorCode.E_INPUT, f"node {node_id} depends_on must be a list of node ids")

    kernel.each(check_node, nodes)
    return nodes


def _dependencies(nodes: list[dict]) -> dict[str, list[str]]:
    ids: set[str] = set()

    def claim_id(node: dict) -> None:
        if node["id"] in ids:
            raise SwarmError(ErrorCode.E_INPUT, f"duplicate node id {node['id']}")
        ids.add(node["id"])

    def known_deps(node: dict) -> list[str]:
        unknown = next((dep for dep in node["depends_on"] if dep not in ids), None)
        if unknown is not None:
            raise SwarmError(ErrorCode.E_INPUT, f"node {node['id']} depends on unknown node {unknown}")
        return list(dict.fromkeys(node["depends_on"]))

    kernel.each(claim_id, nodes)
    return {node["id"]: known_deps(node) for node in nodes}


def _cycle_path(deps: dict[str, list[str]]) -> str:
    """One cycle, found with an explicit stack so a long chain cannot hit Python's recursion limit."""
    white, grey, black = 0, 1, 2
    color = {node_id: white for node_id in deps}

    def search(start: str) -> str | None:
        if color[start] != white:
            return None
        color[start] = grey
        path = [start]
        pending = [iter(deps[start])]

        def walk_edge() -> str | None:
            if not pending:
                return ""
            nxt = next(pending[-1], None)
            if nxt is None:
                color[path.pop()] = black
                pending.pop()
            elif color[nxt] == grey:
                return " -> ".join([*path[path.index(nxt):], nxt])
            elif color[nxt] == white:
                color[nxt] = grey
                path.append(nxt)
                pending.append(iter(deps[nxt]))
            return None

        return kernel.unfold(walk_edge) or None

    return kernel.first(search, deps) or "dependency cycle"


def _topo(nodes: list[dict], deps: dict[str, list[str]]) -> list[str]:
    """Dependency order, stable against the summary's node order. orch_plan indexes dependencies as it goes."""
    names = [node["id"] for node in nodes]
    index = {node_id: i for i, node_id in enumerate(names)}
    indeg = {node_id: len(node_deps) for node_id, node_deps in deps.items()}
    children: dict[str, list[str]] = {node_id: [] for node_id in deps}
    kernel.each_star(
        lambda dep, child: children[dep].append(child),
        ((dep, node_id) for node_id, node_deps in deps.items() for dep in node_deps),
    )
    ready = [index[node_id] for node_id, count in indeg.items() if count == 0]
    heapify(ready)

    def unblock(child: str) -> None:
        indeg[child] -= 1
        if indeg[child] == 0:
            heappush(ready, index[child])

    def take_next() -> tuple[str]:
        node_id = names[heappop(ready)]
        kernel.each(unblock, children[node_id])
        return (node_id,)

    ordered: list[str] = list(kernel.emit_while(lambda: ready, take_next))
    if len(ordered) != len(nodes):
        raise SwarmError(ErrorCode.E_INPUT, f"dependency cycle: {_cycle_path(deps)}")
    return ordered


def _waves(data: dict, deps: dict[str, list[str]]) -> list | None:
    if "waves" not in data:
        return None
    waves = data["waves"]
    if not isinstance(waves, list) or not waves:
        raise SwarmError(ErrorCode.E_INPUT, "waves must be a non-empty list when present")
    seen: dict[str, int] = {}
    numbers: set[int] = set()

    def place_wave(wave: object) -> None:
        if not isinstance(wave, dict):
            raise SwarmError(ErrorCode.E_INPUT, "each wave must be an object")
        number = wave.get("wave")
        if not _int(number):
            raise SwarmError(ErrorCode.E_INPUT, f"wave number {number!r} is not an integer")
        if number in numbers:
            raise SwarmError(ErrorCode.E_INPUT, f"duplicate wave number {number}")
        numbers.add(number)
        if not isinstance(wave.get("parallel"), bool):
            raise SwarmError(ErrorCode.E_INPUT, f"wave {number} parallel must be a boolean")
        ids = wave.get("ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(item, str) for item in ids):
            raise SwarmError(ErrorCode.E_INPUT, f"wave {number} ids must be a non-empty list of node ids")

        def place_node(node_id: str) -> None:
            if node_id not in deps:
                raise SwarmError(ErrorCode.E_INPUT, f"wave {number} names unknown node {node_id}")
            if node_id in seen:
                raise SwarmError(ErrorCode.E_INPUT, f"node {node_id} appears in more than one wave")
            seen[node_id] = number

        kernel.each(place_node, ids)

    kernel.each(place_wave, waves)
    missing = [node_id for node_id in deps if node_id not in seen]
    if missing:
        raise SwarmError(ErrorCode.E_INPUT, f"nodes missing from waves: {', '.join(missing)}")
    misordered = next(
        ((node_id, dep) for node_id, node_deps in deps.items() for dep in node_deps if seen[dep] >= seen[node_id]),
        None,
    )
    if misordered is not None:
        node_id, dep = misordered
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"node {node_id} (wave {seen[node_id]}) depends on {dep} (wave {seen[dep]})",
        )
    return waves


def _check_totals(data: dict, nodes: list[dict]) -> None:
    if "root" in data and not isinstance(data["root"], str):
        raise SwarmError(ErrorCode.E_INPUT, "root must be a string")
    if "totalSteps" not in data:
        return
    if not _int(data["totalSteps"]):
        raise SwarmError(ErrorCode.E_INPUT, "totalSteps must be an integer")
    counted = sum(len(node["steps"]) for node in nodes)
    if data["totalSteps"] != counted:
        raise SwarmError(ErrorCode.E_INPUT, f"totalSteps is {data['totalSteps']} but the nodes have {counted} steps")


def _agents_for(node: dict) -> list[tuple[str, str]]:
    kind = node["kind"]
    if kind in _SINGLE:
        return [_SINGLE[kind]]
    if kind == "critique":
        return list(_CRITIQUE)
    owners = sorted(
        {agent for step in node["steps"] for _path, agent in _files(step)},
        key=lambda agent: int(agent[1:]),
    )
    if not owners:
        return [_DESIGN_DEFAULT]
    return [(agent, _OWNER_CAPABILITY[agent]) for agent in owners]


def _for_agent(step: str, agent: str) -> str | None:
    """The step as this agent's checklist line.

    A step that names no file is shared. A step whose files all belong to one agent is kept whole.
    A step that names two owners is rewritten so this agent is not asked to edit the other owner's files.
    """
    owned = _files(step)
    if not owned:
        return step
    mine = [path for path, owner in owned if owner == agent]
    if not mine:
        return None
    if all(owner == agent for _path, owner in owned):
        return step
    others = [path for path, owner in sorted(owned, key=lambda item: len(item[0]), reverse=True) if owner != agent]
    text = reduce(
        lambda kept, path: re.sub(rf"(?:\s*(?:,|and|or)\s*)?{re.escape(path)}(?:\s*(?:,|and|or)\s*)?", " ", kept, count=1),
        others,
        step,
    )
    return re.sub(r"\s+", " ", text).strip(" ,;:")


def _acceptance(node: dict, agent: str, multi: bool) -> list[str]:
    steps: list[str] = node["steps"]
    if not multi or node["kind"] == "critique":
        return list(steps)
    return [line for step in steps if (line := _for_agent(step, agent))]


def _risk_gates(agent: str) -> tuple[str, list[str]]:
    if agent in _MEDIUM:
        return "medium", ["review", "quality"]
    return "low", ["review"]


def _manifest() -> dict[str, dict]:
    agents = load_manifest()
    if len(agents) != 30:
        raise SwarmError(ErrorCode.E_CONTRACT, f"agents.json has {len(agents)} agents; the swarm has 30")
    return {agent["id"]: agent for agent in agents}


def convert(data: dict, summary_sha256: str) -> dict:
    """Return the custom plan for a validated summary. ``summary_sha256`` is the raw-file digest."""
    graph_id = data.get("graphId")
    if not is_graph_id(graph_id):
        raise SwarmError(ErrorCode.E_INPUT, f"invalid graphId {graph_id!r}: expected ut-<base36>-<8 hex>")
    nodes = _nodes(data)
    deps = _dependencies(nodes)
    order = _topo(nodes, deps)
    waves = _waves(data, deps)
    _check_totals(data, nodes)
    manifest = _manifest()

    by_id = {node["id"]: node for node in nodes}
    chosen = [(by_id[node_id], _agents_for(by_id[node_id])) for node_id in order]

    def check_task_room(task_id: str) -> None:
        check_task_id(task_id, "task id")
        if len(task_id) + _PLANNER_PREFIX_CHARS > 128:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"task id {task_id!r} leaves no room for the planner prefix",
            )

    def split_ids(node: dict, agents: list[tuple[str, str]]) -> list[str]:
        multi = len(agents) > 1
        ids = [f"{node['id']}-{agent.lower()}" if multi else node["id"] for agent, _cap in agents]
        kernel.each(check_task_room, ids)
        return ids

    id_of = {node["id"]: split_ids(node, agents) for node, agents in chosen}
    emitted = [task_id for ids in id_of.values() for task_id in ids]
    if len(emitted) != len(set(emitted)):
        raise SwarmError(ErrorCode.E_INPUT, "task ids collide after splitting nodes")

    def node_tasks(node: dict, agents: list[tuple[str, str]]) -> list[dict]:
        multi = len(agents) > 1
        expanded = [task_id for dep in deps[node["id"]] for task_id in id_of[dep]]

        def build_task(pair: tuple[str, str], task_id: str) -> dict:
            agent, capability = pair
            spec = manifest.get(agent)
            if spec is None:
                raise SwarmError(ErrorCode.E_INPUT, f"agent {agent} is outside the 30")
            if capability not in spec["capabilities"]:
                raise SwarmError(ErrorCode.E_CONTRACT, f"{agent} does not offer {capability}")
            risk, gates = _risk_gates(agent)
            title = node["title"] if not multi else f"{node['title']} [{agent}]"
            return {
                "id": task_id,
                "node_id": node["id"],
                "kind": node["kind"],
                "capability": capability,
                "agent": agent,
                "title": title,
                "depends_on": expanded,
                "gates": gates,
                "risk_class": risk,
                "acceptance": _acceptance(node, agent, multi),
            }

        return [build_task(pair, task_id) for pair, task_id in zip(agents, id_of[node["id"]])]

    tasks = [task for node, agents in chosen for task in node_tasks(node, agents)]

    plan = {"graph_id": graph_id, "summary_sha256": summary_sha256, "tasks": tasks}
    if "root" in data:
        plan["root"] = data["root"]
    if waves is not None:
        plan["waves"] = waves
    return plan


def _dump(plan: dict) -> str:
    return json.dumps(plan, indent=2, ensure_ascii=False) + "\n"


def run(args, ctx) -> dict:
    if ctx.dry_run and not args.summary:
        return {"status": "ok", "tasks": [],
                "summary": "dry-run: would convert an Ultrathink graph summary into a custom plan"}
    if not args.summary:
        raise SwarmError(ErrorCode.E_INPUT, "provide --summary FILE")
    data, digest = _read_summary(Path(args.summary))
    plan = convert(data, digest)
    written = None
    if args.out and not ctx.dry_run:
        dest = Path(args.out)
        if not dest.parent.exists():
            raise SwarmError(ErrorCode.E_INPUT, f"output directory does not exist: {dest.parent}")
        dest.write_text(_dump(plan), encoding="utf-8")
        written = str(dest.resolve())
    return {
        "status": "ok",
        "graph_id": plan["graph_id"],
        "summary_sha256": plan["summary_sha256"],
        "task_count": len(plan["tasks"]),
        "plan": plan,
        "out": written,
        "summary": f"converted {plan['graph_id']} into {len(plan['tasks'])} tasks",
    }


def add_args(parser) -> None:
    parser.add_argument("--summary", help="Ultrathink graph summary JSON (graphId, nodes, waves)")
    parser.add_argument("--out", help="write the orch_plan custom plan JSON to this path")


if __name__ == "__main__":
    sys.exit(AgentScript(
        "A01", "orch_from_graph", run,
        description=__doc__, add_args=add_args,
    ).main())
