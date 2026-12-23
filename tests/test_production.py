#!/usr/bin/env python3
"""Tests for the production stage.

Every test runs verifier/production.py as its own process against the same fake HTTP stores the QA
verifier's tests use, so the exit code is real and the evidence path is the one a production run
takes. No helm and no cluster are needed.

  Health        ready pods, a Service with ready endpoints, and a fresh health signal; and a check
                that could not run is INDETERMINATE, never PASS.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PRODUCTION = os.path.join(ROOT, "verifier", "production.py")

sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "verifier"))
import fake_sources  # noqa: E402
from fake_sources import FakePlatform, pod  # noqa: E402
import verify  # noqa: E402

VALUES = """contract:
  workloads:
    web:
      vmLogs:
        collector: fluent-bit
      applicationLogs:
        source: container
        startupLine: "start worker process"
      vmMetrics:
        collector: node-exporter
      podMetrics:
        collector: kube-state-metrics
      applicationMetrics:
        portRef: app.ports.metrics
        path: /metrics
      extraMonitoring:
        - name: healthz
          kind: blackbox
          probeJob: blackbox-healthz
          probeMetric: probe_success
    worker:
      vmLogs:
        collector: fluent-bit
app:
  ports:
    metrics: 9113
"""

MANIFESTS = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: helm-gate-web
spec:
  replicas: 1
  template:
    metadata:
      annotations:
        helm-gate/workload: web
    spec:
      containers:
        - name: web
          image: nginx:1.27.0
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
          ports:
            - containerPort: 8080
        - name: exporter
          image: nginx/nginx-prometheus-exporter:1.3.0
          readinessProbe:
            httpGet:
              path: /metrics
              port: 9113
          ports:
            - containerPort: 9113
---
apiVersion: v1
kind: Service
metadata:
  name: helm-gate-web
spec:
  selector:
    app: helm-gate-web
  ports:
    - name: http
      port: 80
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: helm-gate-worker
spec:
  replicas: 1
  template:
    metadata:
      annotations:
        helm-gate/workload: worker
    spec:
      containers:
        - name: worker
          image: busybox:1.36
          readinessProbe:
            exec:
              command: ["true"]
"""

WEB = "helm-gate-web-7d9f9c-x2k4p"
WORKER = "helm-gate-worker-6b7c8d-m3n2p"
WEB_IMAGES = {"web": "nginx:1.27.0", "exporter": "nginx/nginx-prometheus-exporter:1.3.0"}
WORKER_IMAGES = {"worker": "busybox:1.36"}


class Base(unittest.TestCase):
    def setUp(self):
        self.platform = FakePlatform().start()
        self.tmp = tempfile.mkdtemp(prefix="gate-production-")
        self.chart = os.path.join(self.tmp, "chart")
        os.makedirs(self.chart)
        with open(os.path.join(self.chart, "values.yaml"), "w", encoding="utf-8") as handle:
            handle.write(VALUES)
        self.manifests = os.path.join(self.tmp, "manifests.yaml")
        with open(self.manifests, "w", encoding="utf-8") as handle:
            handle.write(MANIFESTS)
        self.policy = os.path.join(self.tmp, "policy.yaml")
        shutil.copyfile(os.path.join(ROOT, "policy", "policy.yaml"), self.policy)
        fake_sources.STAMPS = self.stamps_of(self.chart)

        self.build_pods()
        self.platform.endpoints = {"helm-gate-web": {"subsets": [{"addresses": [{"ip": "10.0.0.7"}]}]}}

    def build_pods(self):
        self.platform.pods = [pod(WEB, "web", images=WEB_IMAGES),
                              pod(WORKER, "worker", images=WORKER_IMAGES)]

    def tearDown(self):
        self.platform.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def stamps_of(chart):
        _, sources = verify.chart_inputs(chart)
        return {name: {"helm-gate/contract-hash": verify.checksum_of(block["contract"]),
                       "helm-gate/config-checksum": verify.checksum_of(block["config"])}
                for name, block in sources.items()}

    def run_production(self, *extra):
        argv = [sys.executable, PRODUCTION,
                "--chart", self.chart, "--manifests", self.manifests,
                "--namespace", "helm-gate-prod", "--release", "helm-gate",
                "--revision", "abc1234def", "--policy", self.policy,
                "--k8s-api", self.platform.base, "--metrics-url", self.platform.base,
                "--wait", "0", "--verdict-dir", os.path.join(self.tmp, "verdicts")]
        return subprocess.run(argv + list(extra), capture_output=True, text=True)

    def write_chart(self, values_text, manifests_text=None):
        with open(os.path.join(self.chart, "values.yaml"), "w", encoding="utf-8") as handle:
            handle.write(values_text)
        fake_sources.STAMPS = self.stamps_of(self.chart)
        self.build_pods()
        if manifests_text is not None:
            with open(self.manifests, "w", encoding="utf-8") as handle:
                handle.write(manifests_text)


class Health(Base):
    def test_a_serving_release_passes(self):
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("verdict: PASS"), result.stdout)
        self.assertIn("ok   health/service/helm-gate-web/has-ready-endpoints", result.stdout)
        self.assertIn("ok   health/web/health-signal-is-fresh", result.stdout)

    def test_an_unready_pod_fails(self):
        self.platform.pods[0]["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS health/pods/web/%s/is-ready" % WEB, result.stdout)

    def test_a_service_with_no_ready_endpoint_fails(self):
        self.platform.endpoints = {"helm-gate-web": {"subsets": [{"notReadyAddresses": [{"ip": "10.0.0.9"}]}]}}
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS health/service/helm-gate-web/has-ready-endpoints", result.stdout)
        self.assertIn("no ready endpoint", result.stdout)

    def test_a_missing_endpoints_object_fails(self):
        self.platform.endpoints = {}
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS health/service/helm-gate-web/has-ready-endpoints", result.stdout)

    def test_an_unreadable_endpoints_object_is_indeterminate(self):
        self.platform.fail = {"/endpoints/": 503}
        result = self.run_production()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   health/service/helm-gate-web/has-ready-endpoints", result.stdout)
        self.assertNotIn("verdict: PASS", result.stdout)

    def test_a_stale_health_sample_fails(self):
        """A signal that reported 1 an hour ago says nothing about now."""
        self.platform.query_timestamp = time.time() - 3600
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS health/web/health-signal-is-fresh", result.stdout)
        self.assertIn("outside the", result.stdout)

    def test_a_probe_reporting_zero_fails(self):
        self.platform.query_zero_is_a_sample = True
        self.platform.query_override = lambda expr: 0.0 if expr.startswith("probe_success") else 1.0
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS health/web/health-signal-is-fresh", result.stdout)
        self.assertIn("not healthy", result.stdout)

    def test_an_unreadable_metrics_store_is_indeterminate_not_a_pass(self):
        self.platform.fail = {"/api/v1/query": 503}
        result = self.run_production()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   health/web/health-signal-is-fresh", result.stdout)
        self.assertNotIn("verdict: PASS", result.stdout)

    def test_a_workload_with_no_health_signal_at_all_fails(self):
        """No probe job and no readiness probe: production health is unconfigured, not unproven."""
        self.write_chart(VALUES.replace("""      extraMonitoring:
        - name: healthz
          kind: blackbox
          probeJob: blackbox-healthz
          probeMetric: probe_success
""", ""), MANIFESTS.replace("""          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
""", ""))
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS health/web/health-signal-is-fresh", result.stdout)
        self.assertIn("nothing is the app's own health signal", result.stdout)

    def test_readiness_probes_are_the_signal_when_no_probe_job_is_declared(self):
        self.write_chart(VALUES.replace("""      extraMonitoring:
        - name: healthz
          kind: blackbox
          probeJob: blackbox-healthz
          probeMetric: probe_success
""", ""))
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("every container declares a readiness probe", result.stdout)

    def test_three_declared_replicas_are_not_verified_by_one_pod(self):
        with open(self.manifests, "w", encoding="utf-8") as handle:
            handle.write(MANIFESTS.replace("""metadata:
  name: helm-gate-web
spec:
  replicas: 1""", """metadata:
  name: helm-gate-web
spec:
  replicas: 3"""))
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS health/pods/web/replica-count", result.stdout)

    def test_a_production_run_writes_a_record_that_names_its_stage(self):
        self.assertEqual(self.run_production().returncode, 0)
        directory = os.path.join(self.tmp, "verdicts")
        files = [os.path.join(directory, name) for name in os.listdir(directory)]
        self.assertEqual(len(files), 1, files)
        record = json.load(open(files[0], encoding="utf-8"))
        self.assertEqual(record["stage"], "production")
        self.assertEqual(record["verdict"], "PASS")

    def test_an_unreadable_pod_list_is_indeterminate(self):
        self.platform.fail = {"/pods": 503}
        result = self.run_production()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("the pods could not be read", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
