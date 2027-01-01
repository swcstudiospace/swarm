"""Substrate step of `build_agents.py --install-workspace` (ADR 0001 S4; INST-01..04). Import-only; no CLI.

Two halves, planned together before anything is written, so a refusal leaves the workspace and the config dir as they were:

1. **MCP entries.** For each executing runtime, the `substrate` server in the project file that runtime reads, from the
   spec agent-substrate's projector emits (`swarm/substrate_mcp.json`, see swarm/workspace.py). The projector's rules
   apply unchanged: the entry is added where it is missing, every other entry and key is kept, an identical entry is
   left alone, and a differing `substrate` entry, unparsable JSON or TOML, or a symlink on the way is refused rather
   than replaced. A file that changes is first copied to `<file>.substrate-backup`. The entry names
   `${SUBSTRATE_TOKEN}`; no token value is ever written under the workspace.

2. **Agent env files.** One per agent, 0600, outside the workspace and every git checkout, holding exactly
   `SUBSTRATE_TOKEN=<that agent's token>`. The value comes from `SUBSTRATE_TOKEN_<SURFACE>` in the installer's own
   environment, the name the server reads the same secret under. With that variable unset, a file that already holds a
   usable token is kept, so an operator can create the files by hand and re-run. When neither is there the install
   prints what the operator must create and exits 2: an install that wires the config without the token would 401 on
   every call, and the brief and the trail fail open, so that agent would look almost healthy. The server's
   `/etc/substrate/substrate.env` is never read.

Every runtime the install wires must be able to execute a node, and a node is leased over MCP only (there is no REST
`graph_claim`), so a runtime without an entry in the spec is refused as an executing agent (ADR 0001 S4 criterion 6).
"""
from __future__ import annotations

import json
import os
import sys
import tomllib
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Any, Mapping, TextIO

ROOT = Path(__file__).resolve().parent.parent

sys.path[:0] = [str(p) for p in (ROOT / "scripts", ROOT) if str(p) not in sys.path]
from _install_omp import unsafe_destinations  # noqa: E402 - the same symlink rule as every other destination
from swarm import workspace  # noqa: E402
from swarm.manifest import load_manifest  # noqa: E402
from swarm.substrate_tee import AGENT_SURFACES  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

SPEC = workspace.SPEC
SERVER = workspace.SERVER
RUNTIMES: tuple[str, ...] = tuple(SPEC["runtimes"])


class SubstrateInstallError(Exception):
    """A workspace or config state the substrate step will not write: exit 2, nothing written."""


@dataclass
class FilePlan:
    path: Path
    rel: str
    fmt: str
    runtimes: list[str]
    status: str  # create | append | current
    before: str | None
    after: str
    state: workspace.FileState | None = field(default=None, repr=False)
    backup_state: workspace.FileState | None = field(default=None, repr=False)


@dataclass
class EnvPlan:
    agent_id: str
    surface: str
    var: str  # SUBSTRATE_TOKEN_<SURFACE>: where the installer reads the value
    path: Path
    status: str  # write | current | keep | missing | invalid
    token: str | None = field(default=None, repr=False)  # never printed
    problem: str = ""
    before: workspace.FileState | None = field(default=None, repr=False)


@dataclass
class Plan:
    files: list[FilePlan]
    envs: list[EnvPlan]
    env_dir: Path


# ---------------------------------------------------------------- MCP entries (the projector's rules)

def _same(a: object, b: object) -> bool:
    """Key-order-insensitive, so a hand-written identical entry counts as ours."""
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


def _plan_json(path: Path, before: str | None) -> tuple[str, str]:
    entry = SPEC["json"]
    if before is None:
        return "create", json.dumps({"mcpServers": {SERVER: entry}}, indent=2, ensure_ascii=False) + "\n"
    try:
        doc = json.loads(before)
    except json.JSONDecodeError as e:
        raise SubstrateInstallError(f"{path} is not valid JSON, refusing to touch it: {e}") from None
    if not isinstance(doc, dict):
        raise SubstrateInstallError(f"{path} is not a JSON object, refusing to touch it")
    servers = doc.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise SubstrateInstallError(f"{path} has an mcpServers that is not an object")
    if SERVER in servers:
        if _same(servers[SERVER], entry):
            return "current", before
        raise SubstrateInstallError(
            f"{path} already has an mcpServers.{SERVER} entry that differs from the projection; the installer never "
            "replaces an entry it did not write identically. Remove it and re-run")
    doc["mcpServers"] = {**servers, SERVER: entry}  # appended last, everything else in its original order
    return "append", json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def _without_ours(doc: dict, had_servers: bool) -> dict:
    copy = dict(doc)
    if isinstance(copy.get("mcp_servers"), dict):
        rest = {k: v for k, v in copy["mcp_servers"].items() if k != SERVER}
        if rest or had_servers:
            copy["mcp_servers"] = rest
        else:
            del copy["mcp_servers"]
    return copy


def _plan_toml(path: Path, before: str | None) -> tuple[str, str]:
    block, entry = SPEC["toml"]["block"], SPEC["toml"]["entry"]
    if before is None:
        return "create", block
    try:
        doc = tomllib.loads(before)
    except tomllib.TOMLDecodeError as e:
        raise SubstrateInstallError(f"{path} is not valid TOML, refusing to touch it: {e}") from None
    servers = doc.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        raise SubstrateInstallError(f"{path} has an mcp_servers that is not a table")
    if servers and SERVER in servers:
        if _same(servers[SERVER], entry):
            return "current", before
        raise SubstrateInstallError(
            f"{path} already has an [mcp_servers.{SERVER}] entry that differs from the projection; the installer never "
            "replaces an entry it did not write identically. Remove it and re-run")
    # Appended as text and read back: it must parse, hold exactly our entry and leave every other key as it was. An
    # inline `mcp_servers = { … }` table, for one, cannot be extended this way and is refused rather than rewritten.
    body = before if not before or before.endswith("\n") else before + "\n"
    after = body + ("\n" if body else "") + block
    try:
        reread = tomllib.loads(after)
    except tomllib.TOMLDecodeError as e:
        raise SubstrateInstallError(f"appending to {path} would not parse, so nothing was written: {e}") from None
    ours = (reread.get("mcp_servers") or {}).get(SERVER)
    if not _same(ours, entry) or not _same(_without_ours(reread, servers is not None), doc):
        raise SubstrateInstallError(f"appending [mcp_servers.{SERVER}] to {path} would change other config; add it by hand")
    return "append", after


def plan_mcp(ws: Path, runtimes: list[str]) -> list[FilePlan]:
    """The MCP files to write, grouped by path (Claude and omp share `.mcp.json`). Reads only."""
    by_path: dict[str, FilePlan] = {}

    def add_runtime(runtime: str) -> None:
        rel = SPEC["runtimes"][runtime]["path"]
        if rel in by_path:
            by_path[rel].runtimes.append(runtime)
            return
        path = ws / rel
        unsafe = unsafe_destinations(ws, [path])
        if unsafe:
            raise SubstrateInstallError("; ".join(unsafe) + "; the installer never writes through a symlink")
        state = workspace.file_state(path)
        before = state.data.decode("utf-8") if state is not None else None
        fmt = SPEC["runtimes"][runtime]["format"]
        status, after = (_plan_json if fmt == "json" else _plan_toml)(path, before)
        backup = workspace.file_state(path.with_name(path.name + ".substrate-backup")) if status == "append" else None
        by_path[rel] = FilePlan(path, rel, fmt, [runtime], status, before, after, state, backup)

    kernel.each(add_runtime, runtimes)
    return list(by_path.values())


def _describe_file(f: FilePlan) -> list[str]:
    who = ", ".join(f.runtimes)
    if f.status == "current":
        return [f"= {f.rel}: {SERVER} already present ({who})"]
    added = (SPEC["toml"]["block"].rstrip("\n") if f.fmt == "toml"
             else json.dumps({"mcpServers": {SERVER: SPEC["json"]}}, indent=2))
    return [f"{'+ create' if f.status == 'create' else '+ append to'} {f.rel} ({who}):",
            *(f"    {line}" for line in added.split("\n"))]


def describe_mcp(files: list[FilePlan]) -> list[str]:
    """The same lines `swarm-workspace.ts --plan` prints: per file, what is added."""
    return list(chain.from_iterable(map(_describe_file, files)))


# ---------------------------------------------------------------- agent env files

def location_problem(ws: Path, directory: Path) -> str | None:
    """Why the env files must not live in `directory`, or None. Checked on the real path, so a config dir that is a
    symlink into a dotfiles checkout is caught too."""
    real = directory.resolve()
    if real.is_relative_to(ws.resolve()):
        return f"{directory} is inside the workspace {ws}"
    if real.is_relative_to(ROOT.resolve()):
        return f"{directory} is inside the agent-swarm checkout {ROOT}"
    return next((f"{directory} is inside the git checkout {parent}" for parent in (real, *real.parents) if (parent / ".git").exists()), None)


def _plan_agent_env(ws: Path, env: Mapping[str, str], agent: dict[str, Any]) -> EnvPlan:
    surface = AGENT_SURFACES[agent["id"]]
    var = workspace.server_var(surface)
    path = workspace.env_file(ws, agent["slug"], env)
    given = (env.get(var) or "").strip()
    before = workspace.file_state(path, private=True)
    try:
        held: str | None = workspace.token_value(path, before)
        problem = ""
    except (workspace.EnvFileProblem, OSError) as e:
        held, problem = None, str(e)
    if given and not workspace.valid_token(given):
        return EnvPlan(agent["id"], surface, var, path, "invalid",
                       problem=f"{var} holds whitespace or control characters")
    if given:
        return EnvPlan(agent["id"], surface, var, path, "current" if held == given else "write", given,
                       before=before)
    if held is not None:
        return EnvPlan(agent["id"], surface, var, path, "keep")
    missing = not os.path.lexists(path)
    return EnvPlan(agent["id"], surface, var, path, "missing" if missing else "invalid", problem=problem)


def plan_env(ws: Path, env: Mapping[str, str]) -> list[EnvPlan]:
    return [_plan_agent_env(ws, env, agent) for agent in load_manifest()]


def operator_instructions(plans: list[EnvPlan], directory: Path) -> str:
    """What the operator must create when the install cannot deliver every agent's token (INST-03)."""
    todo = [p for p in plans if p.status in ("missing", "invalid")]
    rows = "\n".join(f"  {p.var:<34} -> {p.path}" + (f"  ({p.problem})" if p.status == "invalid" else "")
                     for p in todo)
    return (
        f"error: the substrate install needs each agent's own token and has no usable one for {len(todo)} agent(s); "
        "nothing was written.\n"
        "For each agent below, either export the variable with the value the server holds for that surface (the same "
        "secret it reads as SUBSTRATE_TOKEN_<SURFACE>; this installer never reads /etc/substrate/substrate.env), or "
        "create the file yourself: mode 0600, owned by the user that runs swarm_run.py, holding exactly one line "
        "SUBSTRATE_TOKEN=<that token>. Then re-run. To install without the substrate, pass --no-substrate.\n"
        f"{rows}\n"
        f"(the files live in {directory}, outside the workspace and every git checkout; XDG_CONFIG_HOME moves it, for "
        "the install and swarm_run.py alike)"
    )


# ---------------------------------------------------------------- plan, preflight, install

def runtime_problem(runtimes: list[str]) -> str | None:
    unknown = [r for r in runtimes if r not in RUNTIMES]
    if not unknown:
        return None
    return (f"error: refusing to wire {', '.join(unknown)} as an executing agent: it has no substrate-mcp entry, and a "
            f"swarm node is leased over MCP only (no REST graph_claim; ADR 0001 S4 criterion 6). Executing runtimes: "
            f"{', '.join(RUNTIMES)}. Nothing was written.")


def plan(ws: Path, runtimes: list[str], env: Mapping[str, str]) -> Plan:
    """Everything the step would write. Reads only; SubstrateInstallError for a state it will not write."""
    ws = Path(ws).resolve()
    problem = runtime_problem(runtimes)
    if problem:
        raise SubstrateInstallError(problem)
    directory = workspace.env_dir(ws, env)
    where = location_problem(ws, directory)
    if where:
        raise SubstrateInstallError(
            f"error: cannot keep the agent env files in {directory}: {where}. Point XDG_CONFIG_HOME, for the install and "
            "for swarm_run.py alike, at a directory outside every git checkout and outside the workspace, and re-run. "
            "Nothing was written.")
    try:
        workspace.check_env_directory(directory)
    except (workspace.EnvFileProblem, OSError) as exc:
        raise SubstrateInstallError(f"error: {exc}. Nothing was written.") from None
    try:
        files = plan_mcp(ws, runtimes)
        envs = plan_env(ws, env)
    except (SubstrateInstallError, workspace.EnvFileProblem, OSError, UnicodeError) as exc:
        raise SubstrateInstallError(f"error: cannot install {SERVER} in {ws}: {exc}. Nothing was written.") from None
    return Plan(files, envs, directory)


def preflight(ws: Path, runtimes: list[str], env: Mapping[str, str] | None = None, *, tokens: bool = True) -> str | None:
    """The error the step would stop on (exit 2), or None. Reads only. `tokens=False` (a dry run) leaves missing tokens
    to the plan it prints."""
    e = os.environ if env is None else env
    try:
        p = plan(ws, runtimes, e)
    except SubstrateInstallError as exc:
        return str(exc)
    if tokens and any(x.status in ("missing", "invalid") for x in p.envs):
        return operator_instructions(p.envs, p.env_dir)
    return None


def _env_action(x: EnvPlan) -> str:
    """What a real run would do with one agent's env file."""
    return {"write": f"would write SUBSTRATE_TOKEN from ${x.var}", "current": f"unchanged (matches ${x.var})",
            "keep": "kept: already holds a token", "missing": f"MISSING: export {x.var} or create the file",
            "invalid": f"UNUSABLE: {x.problem}"}[x.status]


def _outcome(f: FilePlan) -> str:
    """The line reporting what the install did to one MCP file."""
    who = ", ".join(f.runtimes)
    if f.status == "current":
        return f"substrate: {f.path} already has {SERVER} ({who})"
    backup = f"; backup at {f.path}.substrate-backup" if f.before is not None else ""
    return f"substrate: {'created' if f.status == 'create' else 'appended ' + SERVER + ' to'} {f.path} ({who}){backup}"


def _write_atomic(path: Path, text: str) -> None:
    with workspace.FileTransaction() as transaction:
        transaction.stage(path, text.encode("utf-8"))
        transaction.commit()


def install_substrate(ws: Path, runtimes: list[str], dry_run: bool, out: TextIO = sys.stdout,
                      env: Mapping[str, str] | None = None) -> int:
    """Write (or, dry, print) the MCP entries and the agent env files. 0 on success, 2 on a refusal or a token the
    operator still has to provide, with nothing written."""
    ws = Path(ws).resolve()
    e = os.environ if env is None else env

    def say(line: str) -> None:
        print(line, file=out)

    try:
        p = plan(ws, runtimes, e)
    except SubstrateInstallError as exc:
        say(str(exc))
        return 2
    short = [x for x in p.envs if x.status in ("missing", "invalid")]
    if dry_run:
        say(f"dry-run: {SERVER} MCP entries (agent-substrate packages/projector, spec v{SPEC['version']}):")
        kernel.each(say, describe_mcp(p.files))
        say(f"dry-run: agent env files in {p.env_dir} (dir 0700, each file 0600 holding one SUBSTRATE_TOKEN line):")

        kernel.each(say, (f"  {x.path.name:<26} {_env_action(x)}" for x in p.envs))
        if short:
            say(operator_instructions(p.envs, p.env_dir))
            return 2
        return 0
    if short:
        say(operator_instructions(p.envs, p.env_dir))
        return 2
    # All new contents and rollback copies are staged before publishing any config, backup or credential.
    written = sum(x.status == "write" for x in p.envs)
    try:
        with workspace.FileTransaction() as transaction:
            def stage_env(x: EnvPlan) -> None:
                transaction.stage(x.path, f"{workspace.TOKEN}={x.token}\n".encode("utf-8"),
                                  private=True, expected=x.before, check_expected=True)

            def stage_config(f: FilePlan) -> None:
                if f.before is not None:
                    transaction.stage(f.path.with_name(f.path.name + ".substrate-backup"),
                                      f.before.encode("utf-8"), expected=f.backup_state, check_expected=True)
                transaction.stage(f.path, f.after.encode("utf-8"), expected=f.state, check_expected=True)

            kernel.each(stage_env, (x for x in p.envs if x.status == "write"))
            kernel.each(stage_config, (f for f in p.files if f.status != "current"))
            transaction.commit()
    except (OSError, workspace.EnvFileProblem) as exc:
        say(f"error: substrate install failed: {exc}. Re-run after correcting the problem.")
        return 2
    say(f"substrate: {written} agent env file(s) written in {p.env_dir}, {len(p.envs) - written} unchanged "
        "(0600, one SUBSTRATE_TOKEN each)")

    kernel.each(say, map(_outcome, p.files))
    return 0
