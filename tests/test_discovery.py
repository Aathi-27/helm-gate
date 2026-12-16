import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from discovery import discover, extract  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "chart")


def test_resolved_citation_is_kept():
    candidates = extract.deterministic(FIXTURE)
    assert candidates, "the fixture chart declares a probe and a port"
    kept = [c for c in (extract.resolve(FIXTURE, x) for x in candidates) if c]
    assert kept
    for item in kept:
        assert os.path.exists(os.path.join(FIXTURE, item["artifact"]["path"]))
        assert item["artifact"]["line"] >= 1
        assert item["artifact"]["text"]


def test_unresolvable_citation_is_dropped():
    bogus = {
        "id": "ghost",
        "subject": "nothing",
        "expectation": "a line that is not there",
        "artifact": {"path": "templates/app.yaml", "line": 999},
        "token": "/healthz",
        "machine_checkable": True,
        "origin": "derived",
    }
    assert extract.resolve(FIXTURE, bogus) is None
    assert extract.resolve(FIXTURE, dict(bogus, artifact={"path": "templates/app.yaml", "line": 1})) is None
    assert extract.resolve(FIXTURE, dict(bogus, artifact={"path": "templates/nope.yaml", "line": 1})) is None


def test_no_model_path_runs_offline(tmp_path, monkeypatch):
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "MODEL"):
        monkeypatch.delenv(key, raising=False)
    out = tmp_path / "candidates.json"
    assert discover.main(["--repo", FIXTURE, "--out", str(out)]) == 0
    payload = json.loads(out.read_text())
    assert payload["mode"].startswith("deterministic")
    assert payload["candidates"]
    assert all(c["artifact"]["path"] for c in payload["candidates"])


def test_discovery_cannot_change_the_gate_verdict():
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    checker = os.path.join(repo, "checker", "check.py")

    def verdict():
        completed = subprocess.run([sys.executable, checker, "."], capture_output=True, text=True, cwd=repo)
        return completed.stdout.splitlines()[0] if completed.stdout else ""

    before = verdict()
    discover.main(["--repo", repo, "--out", "/tmp/candidates-test.json"])
    assert verdict() == before
    assert before.startswith("verdict:")
