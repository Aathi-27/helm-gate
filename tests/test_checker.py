#!/usr/bin/env python3
"""Tests for the checker itself.

Each class covers one defect found in review, and each test fails without its fix:

  ExitCodes                a violated requirement must never share an exit code with an inability to
                           check, and the first line of output must say in words which happened.
  OneConfigurationSource   declared requirements must be evaluated against the values helm actually
                           rendered with, --set included.
  NoSilentReplacement      a declared requirement must not replace a derived one with the same id, and
                           a dependency must be proven rendered, not merely unpacked in charts/.
  IdsAreUniquePerWorkload  two workloads with a container of the same name must not share ids.

The small charts used here are written into a temporary directory at test time, so the repository
holds no fixture charts to keep in step with the checker.

Run: python3 -m unittest discover -s tests -v     (needs helm on PATH)
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from string import Template
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECK = os.path.join(ROOT, "checker", "check.py")

sys.path.insert(0, os.path.join(ROOT, "checker"))
import check  # noqa: E402

# $name and $port are filled in with string.Template, so the chart's own {{ ... }} is left alone
DEPLOYMENT = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ .Release.Name }}-$name
  labels:
    app: {{ .Release.Name }}-$name
spec:
  replicas: 1
  selector:
    matchLabels:
      app: {{ .Release.Name }}-$name
  template:
    metadata:
      labels:
        app: {{ .Release.Name }}-$name
    spec:
      containers:
        - name: web
          image: nginx:1.27
          ports:
            - name: http
              containerPort: $port
          readinessProbe:
            httpGet:
              path: /healthz
              port: http
---
apiVersion: v1
kind: Service
metadata:
  name: {{ .Release.Name }}-$name
spec:
  selector:
    app: {{ .Release.Name }}-$name
  ports:
    - name: http
      port: 80
      targetPort: http
"""


def write_chart(root, files):
    """Write a throwaway chart: {relative path: content}."""
    for relative, content in files.items():
        path = os.path.join(root, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
    return root


def run(*args, env=None):
    """Run the checker as the gate runs it: a separate process, so its exit code is real."""
    environment = dict(os.environ)
    environment.update(env or {})
    return subprocess.run([sys.executable, CHECK] + list(args),
                          capture_output=True, text=True, env=environment)


def first_line(result):
    lines = (result.stdout or "").strip().splitlines()
    return lines[0] if lines else ""


def ids_in(result):
    found = []
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("ok", "MISS"):
            found.append(parts[1])
    return found


class ExitCodes(unittest.TestCase):
    def test_pass_is_0_and_says_pass(self):
        result = run(".")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(first_line(result).startswith("verdict: PASS"), first_line(result))

    def test_a_violated_requirement_is_1_and_says_fail(self):
        # no Service, so the derived "port is reachable through a Service" requirement is violated
        result = run(".", "--set", "app.service.enabled=false")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue(first_line(result).startswith("verdict: FAIL"), first_line(result))
        self.assertIn("violated", first_line(result))

    def test_missing_helm_is_2_and_says_nothing_was_checked(self):
        result = run(".", env={"PATH": "/usr/bin:/bin", "HELM": ""})
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("INDETERMINATE", first_line(result))
        self.assertIn("nothing was checked", first_line(result))

    def test_a_chart_that_does_not_render_is_2_not_1(self):
        result = run(os.path.join(ROOT, "no-such-chart"))
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("INDETERMINATE", first_line(result))
        self.assertIn("nothing was checked", first_line(result))

    def test_bad_arguments_are_3_and_not_a_verdict(self):
        result = run(".", "--not-a-flag")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn("verdict: PASS", result.stdout)
        self.assertNotIn("verdict: FAIL", result.stdout)


class HelmResolution(unittest.TestCase):
    def test_helm_is_taken_from_env_or_path_and_nowhere_else(self):
        # a guessed absolute path (e.g. /usr/local/bin/helm) would make "helm is missing"
        # impossible to produce on a runner that happens to have helm installed there
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "HELM": ""}, clear=False), \
                mock.patch.object(check.shutil, "which", return_value=None) as which:
            self.assertIsNone(check.helm_binary())
        candidates = [call.args[0] for call in which.call_args_list]
        self.assertNotIn("/usr/local/bin/helm", candidates, candidates)
        self.assertTrue(all(not os.path.isabs(c) for c in candidates), candidates)

    def test_a_helm_on_path_is_used(self):
        tmp = tempfile.mkdtemp(prefix="gate-test-helm-")
        try:
            fake = os.path.join(tmp, "helm")
            with open(fake, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\nexit 1\n")
            os.chmod(fake, 0o755)
            with mock.patch.dict(os.environ, {"PATH": tmp, "HELM": ""}, clear=False):
                self.assertEqual(check.helm_binary(), "helm")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class OneConfigurationSource(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gate-test-values-")
        # the declared requirement reads app.metricsPort; the template renders app.port
        self.chart = write_chart(self.tmp, {
            "Chart.yaml": "apiVersion: v2\nname: effective-values\nversion: 0.1.0\n",
            "values.yaml": ("app:\n  port: 8080\n  metricsPort: 8080\n\n"
                            "requirements:\n  - id: admin-port\n    kind: containerPort\n"
                            "    portRef: app.metricsPort\n"),
            "templates/deploy.yaml": Template(DEPLOYMENT).substitute(
                name="ev", port="{{ .Values.app.port }}"),
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_declared_half_reads_the_values_that_were_rendered(self):
        base = run(self.chart)
        self.assertEqual(base.returncode, 0, base.stdout)
        moved = run(self.chart, "--set", "app.metricsPort=9090")
        self.assertEqual(moved.returncode, 1, moved.stdout)
        self.assertIn("MISS admin-port", moved.stdout)

    def test_metrics_off_is_not_a_requirement_failure(self):
        # the metrics requirement carries "when: app.metrics.enabled", so with metrics off it does
        # not apply. Reading values.yaml instead of the rendered values used to make this a FAIL.
        result = run(".", "--set", "app.metrics.enabled=false", "--advisory")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("not applicable: app.metrics.enabled is false", result.stdout)
        self.assertNotIn("MISS metrics-endpoint", result.stdout)


class NoSilentReplacement(unittest.TestCase):
    def test_a_declared_requirement_cannot_replace_a_derived_one(self):
        shared = "derived/Deployment/release-web/web/port-8080-reachable"
        derived = [{"id": shared, "ok": False, "source": "derived", "detail": "not reachable"}]
        decl = [{"id": shared, "ok": True, "source": "declared", "detail": "someone said so"}]
        merged = check.merge(derived, decl)
        kept = [r for r in merged if r["id"] == shared]
        self.assertEqual(len(kept), 1, "the derived requirement must appear exactly once")
        self.assertEqual(kept[0]["source"], "derived", "the declared copy must not own the id")
        self.assertFalse(kept[0]["ok"], "the derived verdict must survive")
        clashes = [r for r in merged if r["id"].startswith("declared-id-collision/")]
        self.assertEqual(len(clashes), 1)
        self.assertFalse(clashes[0]["ok"], "a collision has to be a violated requirement, not a note")

    def test_a_declared_requirement_without_a_clash_is_kept(self):
        derived = [{"id": "derived/Deployment/release-web/web/port-8080-reachable", "ok": True,
                    "source": "derived", "detail": "reachable"}]
        decl = [{"id": "health-endpoint", "ok": True, "source": "declared", "detail": "serves /healthz"}]
        merged = check.merge(derived, decl)
        self.assertEqual(len(merged), 2)
        self.assertIn("health-endpoint", [r["id"] for r in merged])

    def test_a_dependency_that_renders_nothing_is_violated(self):
        tmp = tempfile.mkdtemp(prefix="gate-test-dep-")
        try:
            chart = write_chart(tmp, {
                "Chart.yaml": ("apiVersion: v2\nname: empty-dep\nversion: 0.1.0\n"
                               "dependencies:\n  - name: ghost\n    version: 0.1.0\n"
                               "    repository: file://charts/ghost\n"),
                "values.yaml": "requirements:\n  - id: ghost\n    kind: dependency\n    chart: ghost\n",
                # unpacked in charts/, and it renders nothing at all
                "charts/ghost/Chart.yaml": "apiVersion: v2\nname: ghost\nversion: 0.1.0\n",
            })
            result = run(chart)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("MISS ghost", result.stdout)
            self.assertIn("nothing from it is in the rendered output", result.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_real_dependency_is_still_satisfied(self):
        result = run(".")
        self.assertIn("ok   datastore", result.stdout)


class IdsAreUniquePerWorkload(unittest.TestCase):
    def test_two_workloads_with_the_same_container_name_keep_separate_ids(self):
        tmp = tempfile.mkdtemp(prefix="gate-test-ids-")
        try:
            chart = write_chart(tmp, {
                "Chart.yaml": "apiVersion: v2\nname: two-workloads\nversion: 0.1.0\n",
                "templates/workloads.yaml": (
                    Template(DEPLOYMENT).substitute(name="alpha", port=8080)
                    + "---\n"
                    + Template(DEPLOYMENT).substitute(name="beta", port=8081)),
            })
            result = run(chart)
            ids = ids_in(result)
            self.assertTrue(ids, result.stdout)
            self.assertEqual(len(ids), len(set(ids)), "duplicate ids: %s" % sorted(ids))
            self.assertTrue(any("Deployment/release-alpha/web" in i for i in ids), ids)
            self.assertTrue(any("Deployment/release-beta/web" in i for i in ids), ids)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
