import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "hooks" / "user_prompt_submit.py"
# D-10: the one prompt list both the TS and the Python classifier suites read.
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "classifier_prompts.json").read_text())


def _load_hook():
    spec = importlib.util.spec_from_file_location("user_prompt_submit", HOOK)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


hook = _load_hook()


def run_hook(prompt: str) -> dict:
    env = {**__import__("os").environ, "AIO_SWARM": "0"}
    p = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"prompt": prompt}),
        capture_output=True,
        text=True,
        env=env,
    )
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout or "{}")


def test_injects_on_feature():
    out = run_hook("implement a new billing feature in the app")
    ctx = out.get("additionalContext", "")
    assert "agent-swarm-orchestrate" in ctx
    assert "a01-orchestrator" in ctx


@pytest.mark.parametrize("prompt", FIXTURE["positive"])
def test_fixture_positive_injects(prompt):
    ctx = run_hook(prompt).get("additionalContext", "")
    assert "agent-swarm-orchestrate" in ctx
    assert "a01-orchestrator" in ctx


@pytest.mark.parametrize("prompt", FIXTURE["negative"])
def test_fixture_negative_silent(prompt):
    """D-09 narrowed classifier: questions, trivial edits, slash/marker prompts and blanks get nothing."""
    assert not run_hook(prompt).get("additionalContext")


def test_silent_on_slash():
    out = run_hook("/uplift last")
    assert not out.get("additionalContext")


def test_never_blocks_on_bad_stdin():
    p = subprocess.run([sys.executable, str(HOOK)], input="not-json", capture_output=True, text=True)
    assert p.returncode == 0


@pytest.mark.parametrize("case", FIXTURE["engagement"], ids=[c["reason"] + ":" + str(i) for i, c in enumerate(FIXTURE["engagement"])])
def test_engagement_reasons_over_fixture(case):
    result = hook.classify_engagement(case["prompt"], {})
    assert result["reason"] == case["reason"]
    expected_decision = {"sdlc_match": "engage_soft", "gsd_autonomous": "gsd_handoff"}.get(case["reason"], "pass")
    assert result["decision"] == expected_decision
    if case["reason"] == "sdlc_match":
        assert result["scope"] is not None
        assert set(result["scope"]) == {"files", "lines"}
    else:
        assert result["scope"] is None


def test_engagement_suppressed_for_swarm_child_and_agent_env():
    prompt = "implement a new billing feature in the app"
    for env in ({"SWARM_CHILD": "1"}, {"SWARM_AGENT": "a05-backend"}):
        result = hook.classify_engagement(prompt, env)
        assert result == {"decision": "pass", "reason": "suppressed", "pattern": "SESSION_SUPPRESSED", "scope": None}


def test_engagement_patterns_are_closed_tokens():
    assert hook.classify_engagement("implement the audit log exporter", {})["pattern"] == "SDLC:implement"
    assert hook.classify_engagement("[agent-swarm:dispatch] implement the plan", {})["pattern"] == "DISPATCH_MARKER"
    assert hook.classify_engagement("explain only: migrate the orders table", {})["pattern"] == "NEGATIVE:explain only"
    assert hook.classify_engagement("/gsd-autonomous", {})["pattern"] == "GSD_AUTONOMOUS"
    assert hook.classify_engagement("the quarterly report is on the shared drive", {})["pattern"] == "NONE"


def test_classified_text_extracts_original():
    wrapped = "<BUILD_PROMPT><ORIGINAL>implement the audit log exporter</ORIGINAL></BUILD_PROMPT>"
    assert hook.classified_text(wrapped) == "implement the audit log exporter"
    # Wrapped SDLC now engages through the boolean oracle as well (py:16-18 gap closed).
    assert hook.classify(wrapped) is True
    assert hook.classify_engagement(wrapped, {})["reason"] == "sdlc_match"


def test_classified_text_entity_decode_amp_last_and_attrs():
    wrapped = (
        '<FIX_PROMPT><ORIGINAL lang="en">fix a &amp;lt;tag&amp;gt; &lt;b&gt; '
        "&quot;c&quot; &apos;d&apos; &amp;amp;</ORIGINAL></FIX_PROMPT>"
    )
    assert hook.classified_text(wrapped) == "fix a &lt;tag&gt; <b> \"c\" 'd' &amp;"


def test_classified_text_non_uplift_and_failures_return_raw():
    assert hook.classified_text("implement a feature") == "implement a feature"
    assert hook.classified_text("<div>implement a feature</div>") == "<div>implement a feature</div>"
    unclosed = "<BUILD_PROMPT><ORIGINAL>implement a feature"
    assert hook.classified_text(unclosed) == unclosed
    # Identifier boundary: <ORIGINALX> is not an opener, the real opener wins.
    tricky = "<BUILD_PROMPT><ORIGINALX>ignore</ORIGINALX><ORIGINAL>implement x</ORIGINAL></BUILD_PROMPT>"
    assert hook.classified_text(tricky) == "implement x"
    # U+212A (Kelvin, lowercases to "k") and U+0130 (multi-char lowercase) also continue the tag name.
    for cont in ("\u212a", "\u0130"):
        tricky = f"<BUILD_PROMPT><ORIGINAL{cont}>ignore</ORIGINAL{cont}><ORIGINAL>implement x</ORIGINAL></BUILD_PROMPT>"
        assert hook.classified_text(tricky) == "implement x", cont


def test_estimate_scope_boundaries():
    assert hook.estimate_scope("implement the thing") == {"files": 0, "lines": 0}
    assert hook.estimate_scope("update src/a.ts and src/b.py and docs/c.md") == {"files": 3, "lines": 0}
    assert hook.estimate_scope("update src/a.ts src/b.py docs/c.md src/d.rs")["files"] == 4
    # Duplicates count once, backticked paths count, plain filenames count.
    assert hook.estimate_scope("fix src/a.ts and src/a.ts plus `lib/b.py` and c.json")["files"] == 3
    assert hook.estimate_scope("write 50 lines in src/a.ts") == {"files": 1, "lines": 50}
    assert hook.estimate_scope("write 51 lines and 20 loc in src/a.ts")["lines"] == 51
    assert hook.estimate_scope("write about lines of code")["lines"] == 0


def _run_main(monkeypatch, capsys, prompt: str) -> tuple[int, str]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"prompt": prompt})))
    rc = hook.main()
    return rc, capsys.readouterr().out


def test_engagement_event_appended_to_swarm_dir(tmp_path, monkeypatch, capsys):
    for var in ("SWARM_DISABLED", "SWARM_CHILD", "SWARM_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path))
    prompt = "implement a new billing feature in the app"
    rc, out = _run_main(monkeypatch, capsys, prompt)
    assert rc == 0
    assert "additionalContext" in out
    lines = (tmp_path / "events.jsonl").read_text().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["schema"] == "swarm.engagement.v1"
    assert event["event"] == "engagement.decision"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", event["ts"])
    assert event["decision"] == "engage_soft"
    assert event["reason"] == "sdlc_match"
    assert event["pattern"] == "SDLC:implement"
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", event["prompt_hash"])
    assert event["prompt_hash"] == "sha256:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    assert event["scope"] == {"files": 0, "lines": 0}
    assert prompt not in lines[0]


def test_engagement_event_for_pass_has_no_scope(tmp_path, monkeypatch, capsys):
    for var in ("SWARM_DISABLED", "SWARM_CHILD", "SWARM_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path))
    rc, out = _run_main(monkeypatch, capsys, "the quarterly report is on the shared drive")
    assert rc == 0
    assert json.loads(out) == {}
    event = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[0])
    assert event["decision"] == "pass"
    assert event["reason"] == "no_sdlc_match"
    assert event["pattern"] == "NONE"
    assert "scope" not in event


def test_engagement_event_hashes_classified_text_for_uplift(tmp_path, monkeypatch, capsys):
    for var in ("SWARM_DISABLED", "SWARM_CHILD", "SWARM_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path))
    wrapped = "<BUILD_PROMPT><ORIGINAL>implement the audit log exporter</ORIGINAL></BUILD_PROMPT>"
    rc, _out = _run_main(monkeypatch, capsys, wrapped)
    assert rc == 0
    event = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[0])
    assert event["reason"] == "sdlc_match"
    expected = "sha256:" + hashlib.sha256(b"implement the audit log exporter").hexdigest()
    assert event["prompt_hash"] == expected


def test_swarm_disabled_emits_no_event(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path))
    monkeypatch.setenv("SWARM_DISABLED", "1")
    rc, out = _run_main(monkeypatch, capsys, "implement a new billing feature in the app")
    assert rc == 0
    assert json.loads(out) == {}
    assert not (tmp_path / "events.jsonl").exists()


def test_engagement_event_fail_open_when_swarm_dir_unwritable(tmp_path, monkeypatch, capsys):
    for var in ("SWARM_DISABLED", "SWARM_CHILD", "SWARM_AGENT"):
        monkeypatch.delenv(var, raising=False)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setenv("SWARM_DIR", str(blocker / "events-dir"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"prompt": "the quarterly report is on the shared drive"})))
    assert hook.main() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {}
    assert "engagement event failed" in captured.err
