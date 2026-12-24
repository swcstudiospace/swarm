"""Policy for the GitHub workflows: every job runs on GitHub-hosted ubuntu-24.04 or, through the repository's runner
variables, on the organisation's single-use pool without fork pull request code; with a read-only token, a bounded job
time and no swallowed failures. Jobs outside wheel.yml also carry the fork-PR guard and start with checkout and the
host-facts step (see STEPS_EXEMPT).

A small checker works on the parsed YAML. The real workflows must pass it, and every rule is proven to bite: a mutated
deep copy of the real document must fail with that rule's violation.
"""

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

HOSTED = "ubuntu-24.04"
SELF_HOSTED = ["self-hosted", "linux", "x64", "omega-ci"]
GUARD = "github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository"
# The pool is chosen by a variable, so it can be switched off without editing a workflow. A job may name it only when fork
# pull requests cannot reach it: either the job's `if` skips them (skips_forks), or the expression sends them to HOSTED.
POOL = "${{ vars.CI_RUNNER || 'ubuntu-24.04' }}"
REVIEW_POOL = "${{ vars.CI_REVIEW_RUNNER || 'ubuntu-24.04' }}"
FORK_SAFE_POOL = "${{ (" + GUARD + ") && vars.CI_RUNNER || 'ubuntu-24.04' }}"
# The review job holds write credentials, so it has a pool of its own that no other workflow may use.
REVIEW_WORKFLOWS = {"muse-review.yml"}
MAX_TIMEOUT_MINUTES = 120
HOST_FACTS = "scripts/ci_host_facts.sh"
# wheel.yml builds the manylinux wheel inside a Docker container and its install job starts from downloaded artifacts,
# so it has neither the fork guard nor the checkout-then-host-facts shape. Its jobs still meet every other rule.
STEPS_EXEMPT = {"wheel.yml"}
# muse-review.yml is the ADR-0021 fleet template (identical edits in every
# caller repo; live-proven driver in ultrathink PR #500): its checkout step
# depends on the preceding PR-resolve step's outputs (steps.pr.outputs.sha),
# so checkout cannot be step 0, and its fix loop needs timeout-minutes 360.
# Only the timeout cap and the step0/step1 host-steps shape are exempted;
# runs-on, the fork guard, continue-on-error and script-ref still apply.
TIMEOUT_360_OK = {"muse-review.yml"}
# ci.yml test job measured ~185min pytest on omega pool (59% at 109min under old 120 bound, 7712df61); capped at 300.
TIMEOUT_300_OK = {("ci.yml", "test")}
HOST_STEPS_EXEMPT = {"muse-review.yml"}
REQUIRED_CI_JOBS = ["test", "rust", "clippy", "parity-rust", "browser", "supply-chain"]
BROWSER_SKIP = "vars.BROWSER_GATE != 'skip'"
SCRIPT_REF = re.compile(r"(?<![\w./-])scripts/[\w./-]*\w")

Document = dict[str, Any]


def skips_forks(condition: object) -> bool:
    """Whether a job `if` cannot be true for a fork pull request: GUARD itself, or GUARD ANDed with more conditions.

    Merely containing GUARD is not enough, since `!(GUARD)` and `(GUARD) || always()` both do.
    """
    text = str(condition or "")
    prefix = f"({GUARD}) && "
    return text == GUARD or (text.startswith(prefix) and "||" not in text[len(prefix) :])


def check_workflow(path: Path, document: Document) -> list[str]:
    """Return one short violation per broken rule, each naming the workflow, the job (if any) and the rule."""
    name = path.name
    violations: list[str] = []
    jobs: dict[str, Any] = document.get("jobs") or {}

    if document.get("permissions") != {"contents": "read"}:
        violations.append(f"{name}: permissions: top-level permissions must equal {{contents: read}}")

    for job_name, job in jobs.items():
        where = f"{name}: job {job_name}"
        steps: list[dict[str, Any]] = job.get("steps") or []

        timeout = job.get("timeout-minutes")
        if name in TIMEOUT_360_OK:
            timeout_max = 360
        elif (name, job_name) in TIMEOUT_300_OK:
            timeout_max = 300
        else:
            timeout_max = MAX_TIMEOUT_MINUTES
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout not in range(1, timeout_max + 1):
            violations.append(f"{where}: timeout: timeout-minutes must be an integer from 1 to {timeout_max}, got {timeout!r}")
        if "continue-on-error" in job or any("continue-on-error" in step for step in steps):
            violations.append(f"{where}: continue-on-error: failures must not be swallowed")
        runner = job.get("runs-on")
        review = name in REVIEW_WORKFLOWS
        allowed = [HOSTED] if review else [HOSTED, FORK_SAFE_POOL]
        if skips_forks(job.get("if")):
            allowed.append(REVIEW_POOL if review else POOL)
        if runner not in allowed:
            violations.append(f"{where}: runs-on: runs-on must be {HOSTED!r} or a fork-safe pool choice, got {runner!r}")
        if name in STEPS_EXEMPT:
            continue

        if not skips_forks(job.get("if")):
            violations.append(f"{where}: guard: the job's if must be the fork guard, or start with it in an && chain")
        first = str(steps[0].get("uses", "")) if steps else ""
        second = str(steps[1].get("run", "")) if len(steps) > 1 else ""
        if name in HOST_STEPS_EXEMPT:
            if not any(HOST_FACTS in str(step.get("run", "")) for step in steps):
                violations.append(f"{where}: host-steps: must run {HOST_FACTS} somewhere (exempt from step order only)")
        elif not first.startswith("actions/checkout") or HOST_FACTS not in second:
            violations.append(f"{where}: host-steps: step 0 must be actions/checkout and step 1 must run {HOST_FACTS}")

    if name == "ci.yml":
        missing = [job for job in REQUIRED_CI_JOBS if job not in jobs]
        if missing:
            violations.append(f"{name}: required-jobs: missing jobs {missing}")
        if "browser" in jobs and BROWSER_SKIP not in str(jobs["browser"].get("if", "")):
            violations.append(f"{name}: job browser: browser-gate: the if must contain {BROWSER_SKIP}")

    for job_name, job in jobs.items():
        for step in job.get("steps") or []:
            run = step.get("run")
            for token in sorted(set(SCRIPT_REF.findall(run if isinstance(run, str) else ""))):
                if not (ROOT / token).is_file():
                    violations.append(f"{name}: job {job_name}: script-ref: {token} does not exist")
    return violations


def _load(path: Path) -> Document:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def real() -> dict[str, Document]:
    return {path.name: _load(path) for path in sorted(WORKFLOWS.glob("*.yml"))}


def test_the_expected_workflows_exist(real: dict[str, Document]) -> None:
    assert {"ci.yml", "wheel.yml"} <= set(real)


@pytest.mark.parametrize("filename", sorted(path.name for path in WORKFLOWS.glob("*.yml")))
def test_real_workflow_passes_the_policy(filename: str, real: dict[str, Document]) -> None:
    assert check_workflow(WORKFLOWS / filename, real[filename]) == []


def test_the_wheel_install_job_runs_the_smoke_gate_after_the_import_gate(real: dict[str, Document]) -> None:
    steps = real["wheel.yml"]["jobs"]["install-and-gate"]["steps"]
    names = [step.get("name") for step in steps]
    smoke = "swarm_tool and swarm_run smoke gate (installed wheel)"
    assert smoke in names
    assert names.index("import gate") < names.index(smoke)
    run = steps[names.index(smoke)]["run"]
    assert "scripts/swarm_tool.py catalog" in run
    assert "scripts/swarm_run.py --dry-run" in run


@dataclass(frozen=True)
class Mutation:
    """One way to break the policy: a change to a deep copy of a real workflow, and the rule that must report it."""

    label: str
    source: str
    rule: str
    mutate: Callable[[Document], None]


def _swap_first_two_steps(document: Document) -> None:
    steps = document["jobs"]["rust"]["steps"]
    steps[0], steps[1] = steps[1], steps[0]


def _drop_host_facts(document: Document) -> None:
    steps = document["jobs"]["clippy"]["steps"]
    document["jobs"]["clippy"]["steps"] = [step for step in steps if HOST_FACTS not in str(step.get("run", ""))]


def _stale_script_reference(document: Document) -> None:
    document["jobs"]["rust"]["steps"][3]["run"] = "scripts/does_not_exist.sh"


MUTATIONS = [
    Mutation("guard dropped from one job", "ci.yml", "guard", lambda d: d["jobs"]["clippy"].pop("if")),
    Mutation("guard replaced by an unrelated condition", "ci.yml", "guard", lambda d: d["jobs"]["rust"].update({"if": "always()"})),
    Mutation("job moved to the self-hosted pool", "ci.yml", "runs-on", lambda d: d["jobs"]["test"].update({"runs-on": SELF_HOSTED})),
    Mutation(
        "wheel.yml job picks the pool without a fork check",
        "wheel.yml",
        "runs-on",
        lambda d: d["jobs"]["wheel"].update({"runs-on": POOL}),
    ),
    Mutation("pool job loses its fork guard", "ci.yml", "runs-on", lambda d: d["jobs"]["test"].update({"runs-on": POOL, "if": "always()"})),
    Mutation("fork guard negated", "ci.yml", "guard", lambda d: d["jobs"]["test"].update({"if": f"!({GUARD})"})),
    Mutation("fork guard ORed away", "ci.yml", "guard", lambda d: d["jobs"]["test"].update({"if": f"({GUARD}) && false || always()"})),
    Mutation("pool job behind a bypassed guard", "ci.yml", "runs-on", lambda d: d["jobs"]["test"].update({"if": f"({GUARD}) || always()"})),
    Mutation(
        "review job moved to the ci pool",
        "muse-review.yml",
        "runs-on",
        lambda d: d["jobs"]["muse-review"].update({"runs-on": FORK_SAFE_POOL}),
    ),
    Mutation("ci job moved to the review pool", "ci.yml", "runs-on", lambda d: d["jobs"]["test"].update({"runs-on": REVIEW_POOL})),
    Mutation("job pinned to ubuntu-22.04", "ci.yml", "runs-on", lambda d: d["jobs"]["rust"].update({"runs-on": "ubuntu-22.04"})),
    Mutation(
        "one job of wheel.yml moved to the self-hosted pool",
        "wheel.yml",
        "runs-on",
        lambda d: d["jobs"]["install-and-gate"].update({"runs-on": SELF_HOSTED}),
    ),
    Mutation(
        "continue-on-error on a step",
        "ci.yml",
        "continue-on-error",
        lambda d: d["jobs"]["rust"]["steps"][3].update({"continue-on-error": True}),
    ),
    Mutation("continue-on-error on a job", "ci.yml", "continue-on-error", lambda d: d["jobs"]["rust"].update({"continue-on-error": False})),
    Mutation("timeout-minutes 301", "ci.yml", "timeout", lambda d: d["jobs"]["test"].update({"timeout-minutes": 301})),
    Mutation("timeout-minutes removed", "ci.yml", "timeout", lambda d: d["jobs"]["supply-chain"].pop("timeout-minutes")),
    Mutation("timeout-minutes not an integer", "wheel.yml", "timeout", lambda d: d["jobs"]["wheel"].update({"timeout-minutes": "30"})),
    Mutation("host-facts step removed", "ci.yml", "host-steps", _drop_host_facts),
    Mutation("steps 0 and 1 swapped", "ci.yml", "host-steps", _swap_first_two_steps),
    Mutation("stale scripts/ reference", "ci.yml", "script-ref", _stale_script_reference),
    Mutation(
        "stale scripts/ reference in wheel.yml",
        "wheel.yml",
        "script-ref",
        lambda d: d["jobs"]["wheel"]["steps"][5].update({"run": "scripts/gone.sh dist"}),
    ),
    Mutation("contents: read permission removed", "ci.yml", "permissions", lambda d: d["permissions"].pop("contents")),
    Mutation("write permission", "wheel.yml", "permissions", lambda d: d.update({"permissions": {"contents": "write"}})),
    Mutation("required job renamed", "ci.yml", "required-jobs", lambda d: d["jobs"].update({"lint": d["jobs"].pop("clippy")})),
    Mutation("browser skip switch removed", "ci.yml", "browser-gate", lambda d: d["jobs"]["browser"].update({"if": GUARD})),
]


@pytest.mark.parametrize("mutation", MUTATIONS, ids=[mutation.label for mutation in MUTATIONS])
def test_each_rule_reports_a_broken_workflow(mutation: Mutation, real: dict[str, Document]) -> None:
    original = real[mutation.source]
    assert check_workflow(WORKFLOWS / mutation.source, original) == []

    document = copy.deepcopy(original)
    mutation.mutate(document)
    assert document != original

    violations = check_workflow(WORKFLOWS / mutation.source, document)
    assert any(f": {mutation.rule}:" in violation for violation in violations), violations


def test_the_violation_names_workflow_and_job() -> None:
    document = _load(WORKFLOWS / "ci.yml")
    del document["jobs"]["rust"]["timeout-minutes"]
    violations = check_workflow(WORKFLOWS / "ci.yml", document)
    assert violations == ["ci.yml: job rust: timeout: timeout-minutes must be an integer from 1 to 120, got None"]
