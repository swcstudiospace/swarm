"""Swarm -> Core tool invocation client (Phase 5, E16 / SPE-47424).

Phase 5 enhancement E16 of the Swarm 20-enhancement programme (P-SPE-20):
a swarm graph step can invoke a Core (gsd-pstack) subcommand tool — in
particular workbook verification — and consume its verdict as
machine-readable evidence, instead of a host reading Core's prose.

Verify-first note (2026-12-19, against gsd-pstack origin/main 90b186c):
the Dec-11 spec framing assumed the invoked entry's stable surface
might be missing. It is not. Core's Phase 4 registry programme landed
the surfaces this client integrates with, and this module builds NO
parallel surface in either repo:

* ``omp-plugin/scripts/verdict_gate.py`` — the workbook verdict gate.
  CLI: ``verdict_gate.py check RUN_RECORD_JSON ENTRY_NAME
  [--registry PATH]``; exit 0 = completable (a pass verdict from one of
  the entry's workbooks, non-empty checks, evidence digest recomputing
  from the evidence bytes at check time), exit 1 = refused with a
  ``FAIL: <reason>`` line. The verdict itself remains Core's artefact;
  Swarm consumes it by reference (record path + entry + digest).
* ``omp-plugin/scripts/workbook_verifier.py`` — workbook discovery.
  CLI: ``workbook_verifier.py discover ENTRY_NAME [--registry PATH]
  [--repo-root PATH]``; prints one ``OK: <id> -> <path>`` or
  ``MISSING: <id> (...)`` line per workbook the registry entry declares,
  exit 0 only when every workbook resolves.
* ``omp-plugin/registry/tools.json`` — the Phase 4 tool registry
  (registry_version 1, 71 tools) both surfaces read.

What was genuinely missing, and is built here (agent-swarm only): any
Swarm-side invocation of Core at all — at verify time
``grep -rn "gsd-pstack|gsd_poteto|verdict_gate|workbook_verifier"
swarm/ omp/src/ python/`` returned no matches. :class:`CoreClient` is
that client, and :mod:`swarm.core_gate` gates transitions on its
verdicts.

Fail-closed discipline, on every path:

* The Core checkout is located explicitly (constructor argument, else
  the ``SWARM_CORE_ROOT`` environment variable). No default path is
  guessed: an unlocated or incomplete Core tree is a typed refusal
  (E-DEP, reason ``core-absent``), never a silent skip and never a pass.
* Only the allowlisted tools in :data:`CORE_TOOLS` can be invoked, each
  with its fixed leading subcommand; there is no free-form command
  surface. Arguments are passed as an argv list (no shell), each
  validated as a plain string.
* A verdict is data, not an exception: Core exit 1 yields a
  :class:`CoreVerdict` with ``status == "fail"`` and Core's own reason.
  Anything else — timeout, spawn failure, an exit code outside {0, 1},
  or output that does not carry the gate's PASS:/FAIL: line — is an
  invocation failure (E-DEP / E-CONTRACT), kept distinct from a fail
  verdict so a gate can tell "Core said fail" from "Core never spoke".
* Invocation is bounded by a timeout (default 30s) and output is
  truncated to a fixed byte cap before it is carried in records.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .errors import ErrorCode, SwarmError

__all__ = [
    "CORE_TOOLS",
    "CORE_ROOT_ENV",
    "DEFAULT_TIMEOUT_S",
    "CoreClient",
    "CoreDiscovery",
    "CoreInvocation",
    "CoreRefused",
    "CoreVerdict",
]

#: Environment variable naming the gsd-pstack (Core) checkout root.
CORE_ROOT_ENV = "SWARM_CORE_ROOT"

DEFAULT_TIMEOUT_S = 30.0
_MAX_OUTPUT_CHARS = 8192

#: The allowlisted Core tools: name -> (script path under the Core root,
#: fixed leading argv). Adding a tool is a deliberate contract change:
#: the script must be a stable Core CLI surface with exit-code semantics.
CORE_TOOLS: dict[str, tuple[str, tuple[str, ...]]] = {
    "workbook-verdict": ("omp-plugin/scripts/verdict_gate.py", ("check",)),
    "workbook-discover": ("omp-plugin/scripts/workbook_verifier.py", ("discover",)),
}


@dataclass(frozen=True)
class CoreInvocation:
    """The raw, bounded outcome of one Core tool invocation."""

    tool: str
    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "argv": list(self.argv),
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


@dataclass(frozen=True)
class CoreVerdict:
    """A Core workbook verdict, consumed by reference.

    ``status`` is Core's own determination (``pass`` / ``fail``);
    ``reason`` is Core's gate line verbatim (the PASS:/FAIL: payload).
    The verdict artefact itself stays in Core's run record — this
    carries the citation (entry, record path, exit code), never a
    re-derivation of Core's checks.
    """

    status: str
    entry_name: str
    record_path: str
    reason: str
    exit_code: int
    tool: str = "workbook-verdict"

    @property
    def passed(self) -> bool:
        return self.status == "pass"

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "status": self.status,
            "entry_name": self.entry_name,
            "record_path": self.record_path,
            "reason": self.reason,
            "exit_code": self.exit_code,
        }


@dataclass(frozen=True)
class CoreDiscovery:
    """Workbook discovery for one registry entry, per Core's verifier."""

    entry_name: str
    ok: bool
    workbooks: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    reason: str = ""
    exit_code: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "entry_name": self.entry_name,
            "ok": self.ok,
            "workbooks": [dict(w) for w in self.workbooks],
            "reason": self.reason,
            "exit_code": self.exit_code,
        }


class CoreRefused(SwarmError):
    """A Core invocation was refused or never produced a usable answer.

    E-DEP when Core is absent/unreachable (no checkout, missing script,
    spawn failure, timeout); E-CONTRACT when Core answered outside its
    contract (an exit code or output shape the surface does not define);
    E-INPUT for a caller-side contract breach (unknown tool, bad args).
    A Core *fail verdict* is never raised as this — it is returned as a
    :class:`CoreVerdict` with ``status == "fail"``.
    """

    def __init__(self, reason: str, detail: str, *, code: ErrorCode = ErrorCode.E_DEP) -> None:
        self.reason = reason
        super().__init__(code, f"core invocation refused ({reason}): {detail}", reason=reason)


#: Runner seam for tests: (argv, timeout_s) -> (exit_code, stdout, stderr).
Runner = Callable[[Sequence[str], float], tuple[int, str, str]]


def _subprocess_runner(argv: Sequence[str], timeout_s: float) -> tuple[int, str, str]:
    done = subprocess.run(
        list(argv), capture_output=True, text=True, timeout=timeout_s, check=False,
    )
    return done.returncode, done.stdout, done.stderr


def _bounded(text: str) -> str:
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + "\n...[truncated]"
    return text


class CoreClient:
    """Invoke allowlisted Core (gsd-pstack) tools from Swarm, fail-closed."""

    def __init__(
        self,
        core_root: str | Path | None = None,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        runner: Runner | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        root_raw: Any = core_root
        if root_raw is None:
            root_raw = (env if env is not None else os.environ).get(CORE_ROOT_ENV)
        self._root = Path(root_raw) if isinstance(root_raw, (str, Path)) and str(root_raw).strip() else None
        if not (isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool) and timeout_s > 0):
            raise CoreRefused("bad-timeout", f"timeout_s must be a positive number, got {timeout_s!r}",
                              code=ErrorCode.E_INPUT)
        self._timeout_s = float(timeout_s)
        self._runner: Runner = runner if runner is not None else _subprocess_runner

    @property
    def core_root(self) -> Path | None:
        return self._root

    def _script_for(self, tool: str) -> tuple[Path, tuple[str, ...]]:
        spec = CORE_TOOLS.get(tool)
        if spec is None:
            raise CoreRefused(
                "unknown-tool",
                f"tool {tool!r} is not in the Core invocation allowlist {sorted(CORE_TOOLS)}",
                code=ErrorCode.E_INPUT,
            )
        if self._root is None:
            raise CoreRefused(
                "core-absent",
                f"no Core checkout located: pass core_root or set {CORE_ROOT_ENV}; "
                "refusing to guess a path or proceed without Core",
            )
        script = self._root / spec[0]
        if not script.is_file():
            raise CoreRefused(
                "core-absent",
                f"Core tool script missing: {script} (checkout at {self._root} is not a gsd-pstack tree)",
            )
        return script, spec[1]

    def invoke(self, tool: str, *args: str) -> CoreInvocation:
        """Run one allowlisted Core tool with plain-string argv (no shell)."""
        script, leading = self._script_for(tool)
        invalid = [arg for arg in args if not isinstance(arg, str) or "\x00" in arg]
        if invalid:
            raise CoreRefused("bad-argument", f"Core argv entries must be plain strings, got {invalid[0]!r}",
                              code=ErrorCode.E_INPUT)
        argv = (sys.executable, str(script), *leading, *args)
        try:
            exit_code, stdout, stderr = self._runner(argv, self._timeout_s)
        except subprocess.TimeoutExpired:
            raise CoreRefused(
                "core-timeout",
                f"Core tool {tool!r} did not answer within {self._timeout_s}s",
            ) from None
        except OSError as exc:
            raise CoreRefused("core-unreachable", f"Core tool {tool!r} could not be spawned: {exc}") from None
        return CoreInvocation(
            tool=tool, argv=tuple(str(a) for a in argv), exit_code=int(exit_code),
            stdout=_bounded(str(stdout)), stderr=_bounded(str(stderr)),
        )

    # -- the workbook verdict surface ------------------------------------

    def workbook_verdict(
        self,
        record_path: str | Path,
        entry_name: str,
        *,
        registry: str | Path | None = None,
    ) -> CoreVerdict:
        """Ask Core's verdict gate about a run record, by reference.

        Runs ``verdict_gate.py check <record> <entry> [--registry ...]``
        in the Core checkout. Exit 0 -> pass verdict; exit 1 -> fail
        verdict carrying Core's reason (returned, not raised). The
        record file must exist on this side of the seam: a missing
        record is a caller error (E-INPUT), never a verdict.
        """
        if not isinstance(entry_name, str) or not entry_name.strip():
            raise CoreRefused("bad-entry", f"entry_name must be a non-empty string, got {entry_name!r}",
                              code=ErrorCode.E_INPUT)
        record = Path(record_path)
        if not record.is_file():
            raise CoreRefused("record-absent", f"run record is not a readable file: {record}",
                              code=ErrorCode.E_INPUT)
        args: list[str] = [str(record), entry_name.strip()]
        if registry is not None:
            args += ["--registry", str(registry)]
        inv = self.invoke("workbook-verdict", *args)
        line = _verdict_line(inv)
        if inv.exit_code == 0 and line.startswith("PASS:"):
            return CoreVerdict(status="pass", entry_name=entry_name.strip(),
                               record_path=str(record), reason=line[len("PASS:"):].strip(),
                               exit_code=inv.exit_code)
        if inv.exit_code == 1 and line.startswith("FAIL:"):
            return CoreVerdict(status="fail", entry_name=entry_name.strip(),
                               record_path=str(record), reason=line[len("FAIL:"):].strip(),
                               exit_code=inv.exit_code)
        raise CoreRefused(
            "core-contract",
            f"verdict_gate answered outside its contract: exit {inv.exit_code}, "
            f"stdout {inv.stdout.strip()[:200]!r}, stderr {inv.stderr.strip()[:200]!r}",
            code=ErrorCode.E_CONTRACT,
        )

    # -- the workbook discovery surface ----------------------------------

    def discover_workbooks(
        self,
        entry_name: str,
        *,
        registry: str | Path | None = None,
        repo_root: str | Path | None = None,
    ) -> CoreDiscovery:
        """Discover + resolve a registry entry's workbooks via Core's verifier."""
        if not isinstance(entry_name, str) or not entry_name.strip():
            raise CoreRefused("bad-entry", f"entry_name must be a non-empty string, got {entry_name!r}",
                              code=ErrorCode.E_INPUT)
        args: list[str] = [entry_name.strip()]
        if registry is not None:
            args += ["--registry", str(registry)]
        if repo_root is not None:
            args += ["--repo-root", str(repo_root)]
        inv = self.invoke("workbook-discover", *args)
        workbooks = tuple(filter(None, map(_workbook_row, inv.stdout.splitlines())))
        if inv.exit_code == 0:
            return CoreDiscovery(entry_name=entry_name.strip(), ok=True,
                                 workbooks=workbooks, exit_code=inv.exit_code)
        if inv.exit_code == 1:
            reason = _first_prefixed(inv.stderr, "FAIL:") or _first_prefixed(inv.stdout, "FAIL:") \
                or "one or more workbooks unresolved (see MISSING lines)"
            return CoreDiscovery(entry_name=entry_name.strip(), ok=False,
                                 workbooks=workbooks, reason=reason, exit_code=inv.exit_code)
        raise CoreRefused(
            "core-contract",
            f"workbook_verifier answered outside its contract: exit {inv.exit_code}, "
            f"stderr {inv.stderr.strip()[:200]!r}",
            code=ErrorCode.E_CONTRACT,
        )


def _workbook_row(raw: str) -> dict[str, Any] | None:
    """One `workbook_verifier` report line as a workbook record; None for any other line."""
    line = raw.strip()
    if line.startswith("OK: "):
        wb, _, resolved = line[len("OK: "):].partition(" -> ")
        return {"workbook_id": wb.strip(), "resolved_path": resolved.strip() or None, "resolved": True}
    if line.startswith("MISSING: "):
        wb = line[len("MISSING: "):].split(" (", 1)[0].strip()
        return {"workbook_id": wb, "resolved_path": None, "resolved": False}
    return None


def _verdict_line(inv: CoreInvocation) -> str:
    """The gate's verdict line: stdout first, stderr as fallback."""
    return next(
        (
            line
            for text in (inv.stdout, inv.stderr)
            for line in map(str.strip, text.splitlines())
            if line.startswith(("PASS:", "FAIL:"))
        ),
        "",
    )


def _first_prefixed(text: str, prefix: str) -> str:
    lines = map(str.strip, text.splitlines())
    return next((line[len(prefix):].strip() for line in lines if line.startswith(prefix)), "")
