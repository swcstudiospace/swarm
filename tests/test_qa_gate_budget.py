"""D3: the quality gate's test runners share one budget (the runner's task timeout less a verdict margin). A runner the
budget cuts short, or that starts once it is spent, is a recorded failure that names the budget, so the gate writes its
verdict instead of being killed without one."""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SIGNING_VARS = ("SWARM_SIGNING_KEY", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE", "SWARM_REQUIRE_KEY",
                "SWARM_ALLOW_INSECURE_DEV_KEY")


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _runner(name, seconds):
    """A stand-in test runner that sleeps for `seconds` and then passes."""
    return {"name": name, "cmd": [sys.executable, "-c", f"import time; time.sleep({seconds})"],
            "pass_re": r"(\d+) passed", "fail_re": r"(\d+) failed|(\d+) error"}


def _run_gate(tmp_path, monkeypatch, runners, budget_s):
    from swarm.script_base import Ctx
    for var in SIGNING_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    qa = _load("qa_gate_budget_under_test", "scripts/qa_gate.py")
    monkeypatch.setattr(qa, "detect_runners", lambda root: runners)
    args = SimpleNamespace(risk_class="low", tier="unit", timeout=1800, min_coverage=0, per_target_findings=None,
                           budget_s=budget_s)
    ctx = Ctx("A08", "qa_gate", None, None, False, tmp_path)
    return qa.run(args, ctx)


def test_runners_within_the_budget_pass(tmp_path, monkeypatch):
    result = _run_gate(tmp_path, monkeypatch, [_runner("fast-a", 0.1), _runner("fast-b", 0.1)], budget_s=30)
    assert result["verdict"] == "pass"
    assert [e["returncode"] for e in result["executed"]] == [0, 0]
    assert not [f for f in result["findings"] if "budget" in f["summary"]]


def test_two_runners_past_the_budget_fail_naming_it(tmp_path, monkeypatch):
    """The first runner finishes; the second runs past what the budget leaves and is cut short. Before the fix it ran to
    completion, so the gate passed with its runners' combined time over the budget."""
    result = _run_gate(tmp_path, monkeypatch, [_runner("quick", 0.2), _runner("slow", 3)], budget_s=1.0)
    assert result["verdict"] == "fail", result["findings"]
    cut = [f for f in result["findings"] if "budget" in f["summary"]]
    assert len(cut) == 1 and cut[0]["summary"].startswith("slow ") and "1s" in cut[0]["summary"], result["findings"]
    assert [e["returncode"] for e in result["executed"]] == [0, None]


def test_runner_starting_after_the_budget_is_spent_fails_naming_it(tmp_path, monkeypatch):
    result = _run_gate(tmp_path, monkeypatch, [_runner("long", 3), _runner("never-started", 0.1)], budget_s=1.0)
    assert result["verdict"] == "fail", result["findings"]
    summaries = [f["summary"] for f in result["findings"] if "budget" in f["summary"]]
    assert any(s.startswith("never-started ") and "was spent" in s for s in summaries), summaries
    assert any(s.startswith("long ") for s in summaries), summaries


def test_runner_gives_the_quality_gate_a_budget_inside_its_timeout(tmp_path, monkeypatch):
    """The runner's quality gate gets its own clock, its timeout less a margin for the verdict write, so the gate records
    a verdict before the runner would kill it."""
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    sr = _load("swarm_run_budget_under_test", "scripts/swarm_run.py")
    seen = {}

    class GateGroup:
        stopped = []

        def __init__(self, cmd, **kw):
            seen["argv"] = cmd
            self.proc = type("P", (), {"returncode": 0, "communicate": lambda self, timeout: ("", "")})()

        def close(self):
            pass

    monkeypatch.setattr(sr, "ChildGroup", GateGroup)
    task = {"task_id": "T-qa", "correlation_id": "c", "notes_json": {"gate": "quality"}}
    sr.run_gate_script(task, tmp_path, tmp_path / ".swarm", dry_run=False, timeout=1800)
    argv = seen["argv"]
    budget = float(argv[argv.index("--budget-s") + 1])
    assert 0 < budget < 1800 and 1800 - budget <= 60, budget
