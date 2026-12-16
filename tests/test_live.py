import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECKER = os.path.join(REPO, "checker", "check.py")


def rendered_items(tmp_path):
    import yaml
    completed = subprocess.run(["helm", "template", "helm-gate", "."], capture_output=True, text=True, cwd=REPO)
    assert completed.returncode == 0, completed.stderr
    items = [d for d in yaml.safe_load_all(completed.stdout) if isinstance(d, dict)]
    path = tmp_path / "live.json"
    path.write_text(json.dumps({"items": items}))
    return path, items


def run(*args):
    return subprocess.run([sys.executable, CHECKER, *args], capture_output=True, text=True, cwd=REPO)


def test_live_mode_passes_on_a_consistent_namespace(tmp_path):
    path, _items = rendered_items(tmp_path)
    completed = run("--live-from", str(path), "--namespace", "helm-gate-demo")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.splitlines()[0] == "verdict: PASS"
    assert "checked against the live objects" in completed.stdout
    assert "no model was consulted" in completed.stdout


def test_live_mode_fails_when_a_requirement_is_unsatisfied(tmp_path):
    path, items = rendered_items(tmp_path)
    without_service = [i for i in items if i.get("kind") != "Service"]
    assert len(without_service) < len(items)
    path.write_text(json.dumps({"items": without_service}))
    completed = run("--live-from", str(path), "--namespace", "helm-gate-demo")
    assert completed.returncode == 1
    assert completed.stdout.splitlines()[0] == "verdict: FAIL"
    assert "MISS" in completed.stdout


def test_live_mode_refuses_without_a_namespace():
    completed = run("--live")
    assert completed.returncode == 2
    assert "NAMESPACE_MISSING" in completed.stdout


def test_no_model_in_the_hook_path():
    source = open(CHECKER, encoding="utf-8").read()
    assert "discovery" not in source
    assert "openai" not in source.lower()
