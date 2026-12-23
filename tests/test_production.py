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
  replicas: 2
  template:
    metadata:
      labels:
        app: helm-gate-web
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
          resources:
            limits:
              cpu: 200m
              memory: 128Mi
          ports:
            - containerPort: 8080
        - name: exporter
          image: nginx/nginx-prometheus-exporter:1.3.0
          readinessProbe:
            httpGet:
              path: /metrics
              port: 9113
          resources:
            limits:
              cpu: 100m
              memory: 64Mi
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
  replicas: 2
  template:
    metadata:
      labels:
        app: helm-gate-worker
      annotations:
        helm-gate/workload: worker
    spec:
      containers:
        - name: worker
          image: busybox:1.36
          readinessProbe:
            exec:
              command: ["true"]
          resources:
            limits:
              cpu: 100m
              memory: 64Mi
"""

WEB = "helm-gate-web-7d9f9c-x2k4p"
WEB2 = "helm-gate-web-7d9f9c-b8v7q"
WORKER = "helm-gate-worker-6b7c8d-m3n2p"
WORKER2 = "helm-gate-worker-6b7c8d-r4t9w"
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
        pods = [pod(WEB, "web", images=WEB_IMAGES), pod(WEB2, "web", images=WEB_IMAGES),
                pod(WORKER, "worker", images=WORKER_IMAGES),
                pod(WORKER2, "worker", images=WORKER_IMAGES)]
        for item in pods:
            for container in item["spec"]["containers"]:
                container["resources"] = {"limits": {"cpu": "100m", "memory": "64Mi"}}
                container["readinessProbe"] = {"httpGet": {"path": "/healthz", "port": 8080}}
        self.platform.pods = pods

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

    def append_policy(self, text):
        with open(self.policy, "a", encoding="utf-8") as handle:
            handle.write(text)

    def write_chart_yaml(self, text):
        with open(os.path.join(self.chart, "Chart.yaml"), "w", encoding="utf-8") as handle:
            handle.write(text)
        fake_sources.STAMPS = self.stamps_of(self.chart)
        self.build_pods()

    def write_dependency(self, name, values_text):
        directory = os.path.join(self.chart, "charts", name)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "values.yaml"), "w", encoding="utf-8") as handle:
            handle.write(values_text)
        fake_sources.STAMPS = self.stamps_of(self.chart)
        self.build_pods()

    def write_manifests(self, text):
        with open(self.manifests, "w", encoding="utf-8") as handle:
            handle.write(text)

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
  replicas: 2""", """metadata:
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


class AntiPatterns(Base):
    """One test per rule, so a rule that is removed fails a test that names it."""

    def test_a_single_replica_in_production_fails(self):
        self.write_manifests(MANIFESTS.replace("""metadata:
  name: helm-gate-web
spec:
  replicas: 2""", """metadata:
  name: helm-gate-web
spec:
  replicas: 1"""))
        self.platform.pods = [self.platform.pods[0]] + self.platform.pods[2:]
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS antipattern/web/single-replica", result.stdout)
        self.assertIn("one lost node", result.stdout)

    def test_a_container_without_resource_limits_fails(self):
        self.write_manifests(MANIFESTS.replace("""          resources:
            limits:
              cpu: 100m
              memory: 64Mi
          ports:
            - containerPort: 9113""", """          ports:
            - containerPort: 9113"""))
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS antipattern/web/exporter/has-resource-limits", result.stdout)
        self.assertIn("no cpu or memory limit", result.stdout)

    def test_a_container_without_a_readiness_probe_fails(self):
        self.write_manifests(MANIFESTS.replace("""          readinessProbe:
            exec:
              command: ["true"]
""", ""))
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS antipattern/worker/worker/has-readiness-probe", result.stdout)

    def test_a_latest_tag_fails(self):
        self.write_manifests(MANIFESTS.replace("image: nginx:1.27.0", "image: nginx:latest"))
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS antipattern/web/web/image-is-not-a-floating-tag", result.stdout)
        self.assertIn("an unpinned or latest tag", result.stdout)

    def test_an_image_pinned_by_digest_is_accepted(self):
        digest = "@sha256:" + "a" * 64
        self.write_manifests(MANIFESTS.replace("image: nginx:1.27.0", "image: nginx" + digest))
        self.platform.pods[0]["spec"]["containers"][0]["image"] = "nginx" + digest
        self.platform.pods[1]["spec"]["containers"][0]["image"] = "nginx" + digest
        result = self.run_production()
        self.assertIn("ok   antipattern/web/web/image-is-not-a-floating-tag", result.stdout)

    def test_a_service_whose_selector_matches_nothing_fails(self):
        self.write_manifests(MANIFESTS.replace("""  selector:
    app: helm-gate-web
""", """  selector:
    app: nothing-renders-this
"""))
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS antipattern/service/helm-gate-web/selector-matches-a-workload", result.stdout)

    def test_a_live_container_without_limits_fails_even_when_the_render_has_them(self):
        """The render is a promise; the pod spec is what runs."""
        del self.platform.pods[0]["spec"]["containers"][0]["resources"]
        result = self.run_production()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS antipattern/live/web/web/has-resource-limits", result.stdout)
        self.assertIn("ok   antipattern/web/web/has-resource-limits", result.stdout)

    def test_an_advisory_rule_does_not_fail_the_run(self):
        self.write_manifests(MANIFESTS.replace("""metadata:
  name: helm-gate-web
spec:
  replicas: 2""", """metadata:
  name: helm-gate-web
spec:
  replicas: 1"""))
        self.platform.pods = [self.platform.pods[0]] + self.platform.pods[2:]
        self.append_policy("production:\n  antiPatterns:\n    single-replica: advisory\n")
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("n/r  antipattern/web/single-replica", result.stdout)
        self.assertIn("advisory (single-replica)", result.stdout)

    def test_a_policy_naming_a_rule_that_does_not_exist_is_an_error(self):
        self.append_policy("production:\n  antiPatterns:\n    no-such-rule: fail\n")
        result = self.run_production()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("rule(s) that do not exist", result.stdout)

    def test_a_policy_with_an_unknown_severity_is_an_error(self):
        self.append_policy("production:\n  antiPatterns:\n    single-replica: warn\n")
        result = self.run_production()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("not fail or advisory", result.stdout)


class CrossDependency(Base):
    """The narrow version: a declared dependency has to be a live object in this release."""

    def test_no_declared_dependency_is_reported_as_nothing_to_correlate(self):
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cross-dependency/nothing-declared", result.stdout)
        self.assertIn("nothing to correlate", result.stdout)

    def test_a_dependency_with_a_live_workload_passes(self):
        self.write_dependency("worker", "image: busybox:1.36\n")
        self.write_chart_yaml("apiVersion: v2\nname: shop\nversion: 0.1.0\n"
                              "dependencies:\n  - name: worker\n    version: 0.1.0\n")
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok   cross-dependency/worker/resolves-to-a-live-object", result.stdout)
        self.assertIn("live pod(s) carry the dependency's workload", result.stdout)

    def test_a_dependency_that_renders_nothing_is_indeterminate(self):
        self.write_dependency("cache", "image: redis:7\n")
        self.write_chart_yaml("apiVersion: v2\nname: shop\nversion: 0.1.0\n"
                              "dependencies:\n  - name: cache\n    version: 0.1.0\n")
        result = self.run_production()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   cross-dependency/cache/resolves-to-a-live-object", result.stdout)
        self.assertIn("resolves to nothing", result.stdout)
        self.assertNotIn("verdict: PASS", result.stdout)

    def test_a_dependency_disabled_by_its_condition_is_not_checked(self):
        self.write_dependency("worker", "image: busybox:1.36\n")
        self.write_chart_yaml("apiVersion: v2\nname: shop\nversion: 0.1.0\n"
                              "dependencies:\n  - name: worker\n    version: 0.1.0\n"
                              "    condition: worker.enabled\n")
        self.write_chart(VALUES + "worker:\n  enabled: false\n")
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("n/r  cross-dependency/worker/resolves-to-a-live-object", result.stdout)
        self.assertIn("not applicable", result.stdout)

    def test_a_dependency_that_renders_but_has_no_live_object_is_indeterminate(self):
        self.write_dependency("worker", "image: busybox:1.36\n")
        self.write_chart_yaml("apiVersion: v2\nname: shop\nversion: 0.1.0\n"
                              "dependencies:\n  - name: worker\n    version: 0.1.0\n")
        self.platform.pods = [item for item in self.platform.pods if item["metadata"]["name"] != WORKER
                              and item["metadata"]["name"] != WORKER2]
        result = self.run_production()
        self.assertIn("??   cross-dependency/worker/resolves-to-a-live-object", result.stdout)
        self.assertIn("nothing proves it is live", result.stdout)

    def test_a_dependency_that_renders_only_a_live_service_passes(self):
        self.write_dependency("datastore", "image: nginx:1.27.0\n")
        self.write_chart_yaml("apiVersion: v2\nname: shop\nversion: 0.1.0\n"
                              "dependencies:\n  - name: datastore\n    version: 0.1.0\n")
        self.write_manifests(MANIFESTS + """---
apiVersion: v1
kind: Service
metadata:
  name: helm-gate-datastore
  labels:
    app: helm-gate-datastore
spec:
  selector:
    app: helm-gate-web
  ports:
    - name: http
      port: 80
""")
        self.platform.endpoints["helm-gate-datastore"] = {"subsets": [{"addresses": [{"ip": "10.0.0.8"}]}]}
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok   cross-dependency/datastore/resolves-to-a-live-object", result.stdout)
        self.assertIn("which exist in this release's namespace", result.stdout)

    def test_a_dependency_whose_only_service_is_absent_is_indeterminate(self):
        self.write_dependency("datastore", "image: nginx:1.27.0\n")
        self.write_chart_yaml("apiVersion: v2\nname: shop\nversion: 0.1.0\n"
                              "dependencies:\n  - name: datastore\n    version: 0.1.0\n")
        self.write_manifests(MANIFESTS + """---
apiVersion: v1
kind: Service
metadata:
  name: helm-gate-datastore
  labels:
    app: helm-gate-datastore
spec:
  selector:
    app: helm-gate-web
  ports:
    - name: http
      port: 80
""")
        result = self.run_production()
        self.assertIn("??   cross-dependency/datastore/resolves-to-a-live-object", result.stdout)
        self.assertIn("are not in the namespace, so it resolves to nothing", result.stdout)

    def test_a_values_requirement_of_kind_dependency_is_correlated_too(self):
        """The chart states the same dependency in values.yaml; both declarations are read."""
        self.write_chart(VALUES + """requirements:
  - id: worker
    kind: dependency
    chart: worker
""")
        result = self.run_production()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok   cross-dependency/worker/resolves-to-a-live-object", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
