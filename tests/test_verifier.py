#!/usr/bin/env python3
"""Tests for the post-deploy verifier.

Every test runs the verifier as its own process against fake HTTP stores, so the exit code is real
and the evidence path is the same one a cluster run takes. No helm and no cluster are needed.

Each class covers one rule of the design:

  Verdicts       a violation is FAIL, an unreadable store is INDETERMINATE, and neither is a PASS.
  Evidence       a startup line, a target, a UID series and an exporter metric are each required.
  Accounting     a pod the chart does not account for fails the run.
  Policy         an exemption is a request: granted, expired and absent are three different results.
  Binding        a pod that is not the rendered release, or is pinned by tag, is not verified.
  Record         a promotion reads a verdict record and refuses a missing, expired or failed one.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
VERIFY = os.path.join(ROOT, "verifier", "verify.py")

sys.path.insert(0, HERE)
from fake_sources import (FakePlatform, app_log, node_log, node_target, pod,  # noqa: E402
                          target)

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
          image: nginx:latest
        - name: exporter
          image: nginx/nginx-prometheus-exporter:1.3.0
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: helm-gate-datastore
spec:
  replicas: 1
  template:
    metadata:
      annotations:
        helm-gate/workload: datastore
    spec:
      containers:
        - name: datastore
          image: nginx:latest
"""

WEB = "helm-gate-web-1"
DATASTORE = "helm-gate-datastore-1"
STARTUP = "2026/12/24 00:00:00 [notice] 1#1: start worker process 29"


class Base(unittest.TestCase):
    def setUp(self):
        self.platform = FakePlatform().start()
        self.tmp = tempfile.mkdtemp(prefix="gate-verify-")
        self.manifests = os.path.join(self.tmp, "manifests.yaml")
        with open(self.manifests, "w", encoding="utf-8") as handle:
            handle.write(MANIFESTS)
        self.verdicts = os.path.join(self.tmp, "verdicts")
        self.policy = os.path.join(self.tmp, "policy.yaml")
        shutil.copyfile(os.path.join(ROOT, "policy", "policy.yaml"), self.policy)
        self.chart = ROOT

        self.platform.pods = [pod(WEB, "web"),
                              pod(DATASTORE, "datastore", images={"datastore": "nginx:latest"})]
        self.platform.targets = [node_target(), target(WEB)]
        self.platform.rules = ["ShopHealthProbeFailing", "ShopMetricsEndpointDown"]
        self.platform.logs = [node_log(), app_log(WEB, STARTUP)]

    def tearDown(self):
        self.platform.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_verify(self, *extra, command="check"):
        argv = [sys.executable, VERIFY, command,
                "--chart", self.chart,
                "--namespace", "helm-gate-demo",
                "--release", "helm-gate",
                "--revision", "abc1234def",
                "--verdict-dir", self.verdicts,
                "--policy", self.policy]
        if command == "check":
            argv += ["--manifests", self.manifests,
                     "--k8s-api", self.platform.base,
                     "--metrics-url", self.platform.base,
                     "--logs-url", self.platform.base,
                     "--wait", "0"]
        return subprocess.run(argv + list(extra), capture_output=True, text=True)

    def set_policy(self, old, new):
        with open(self.policy, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn(old, text, "the test's policy edit did not match the file")
        with open(self.policy, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old, new))


class Verdicts(Base):
    def test_a_healthy_release_passes(self):
        result = self.run_verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("verdict: PASS"), result.stdout)

    def test_a_missing_startup_line_is_a_failure(self):
        self.platform.logs = [node_log()]          # the pod logs nothing matching its startup line
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("verdict: FAIL"), result.stdout)
        self.assertIn("MISS logs/web/%s/application-log-startup-line" % WEB, result.stdout)

    def test_an_unreadable_metrics_store_is_indeterminate_not_a_pass(self):
        self.platform.fail = {"/api/v1/targets": 503, "/api/v1/query": 503}
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("verdict: INDETERMINATE"), result.stdout)
        self.assertIn("could not be read", result.stdout)
        self.assertNotIn("verdict: PASS", result.stdout)

    def test_an_unreadable_log_store_is_indeterminate(self):
        self.platform.fail = {"/select/logsql/query": 500}
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   logs/web/%s/application-log-startup-line" % WEB, result.stdout)

    def test_a_malformed_contract_is_an_error_not_a_verdict(self):
        self.chart = os.path.join(self.tmp, "chart")
        os.makedirs(self.chart, exist_ok=True)
        with open(os.path.join(self.chart, "values.yaml"), "w", encoding="utf-8") as handle:
            handle.write("contract:\n  workloads:\n    web:\n      vmLogs: {collector: fluent-bit}\n"
                         "      nonsense: true\n")
        result = self.run_verify()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("ERROR", result.stdout)
        self.assertIn("unknown key", result.stdout)


class Evidence(Base):
    def test_a_target_that_is_down_fails_the_application_metrics(self):
        self.platform.targets = [node_target(), target(WEB, health="down")]
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS metrics/web/%s/application-metrics-target-up" % WEB, result.stdout)

    def test_a_target_on_the_wrong_path_fails_the_application_metrics(self):
        self.platform.targets = [node_target(), target(WEB, path="/stats")]
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("none reads port 9113 at /metrics", result.stdout)

    def test_a_missing_exporter_success_metric_fails(self):
        self.platform.query_override = lambda expr: 0.0 if "nginx_exporter_up" in expr else 1.0
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS exporters/web/nginx/%s-success-metric" % WEB, result.stdout)

    def test_a_missing_pod_uid_series_fails(self):
        self.platform.query_override = lambda expr: 0.0 if "kube_pod_info" in expr else 1.0
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS metrics/web/%s/pod-metrics-series" % WEB, result.stdout)

    def test_an_unloaded_alert_rule_fails(self):
        self.platform.rules = ["ShopMetricsEndpointDown"]
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS monitoring/web/healthz-rule-loaded", result.stdout)


class Accounting(Base):
    def test_a_pod_the_chart_does_not_account_for_fails(self):
        self.platform.pods.append(pod("stray-1", None, annotations=False))
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS namespace/stray-1/is-accounted-for", result.stdout)

    def test_a_pod_annotated_with_an_unknown_workload_fails(self):
        self.platform.pods.append(pod("other-1", "billing"))
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("no contract entry matches", result.stdout)


class Policy(Base):
    def test_a_granted_exemption_is_skipped_and_never_counted_as_verified(self):
        result = self.run_verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("skip exempt/datastore/applicationMetrics", result.stdout)
        self.assertIn("exempt (not verified)", result.stdout)

    def test_an_exemption_the_policy_does_not_grant_fails(self):
        self.set_policy("    classes: [applicationLogs, applicationMetrics]\n",
                        "    classes: [applicationLogs]\n")
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS exempt/datastore/applicationMetrics", result.stdout)
        self.assertIn("grants none", result.stdout)

    def test_an_expired_exemption_fails(self):
        self.set_policy('expires: "2027-06-30"', 'expires: "2020-01-01"')
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("expired on 2020-01-01", result.stdout)


class Binding(Base):
    def test_a_pod_running_a_different_image_than_the_render_fails(self):
        self.platform.pods[0]["spec"]["containers"][0]["image"] = "nginx:1.25"
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS binding/web/%s/image-matches-render" % WEB, result.stdout)

    def test_a_tag_only_image_fails_where_the_policy_requires_digests(self):
        self.set_policy("imageBinding: tag", "imageBinding: digest")
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS binding/web/%s/image-is-pinned-by-digest" % WEB, result.stdout)
        self.assertIn("pinned by tag only", result.stdout)

    def test_an_unready_pod_fails(self):
        self.platform.pods[0]["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS pods/web/%s/is-ready" % WEB, result.stdout)


class Record(Base):
    def record_path(self):
        files = [os.path.join(self.verdicts, n) for n in os.listdir(self.verdicts)]
        self.assertEqual(len(files), 1, files)
        return files[0]

    def images(self):
        return ["--image", "web=nginx:latest",
                "--image", "web=nginx/nginx-prometheus-exporter:1.3.0",
                "--image", "datastore=nginx:latest"]

    def test_a_passing_run_writes_a_record_a_promotion_accepts(self):
        self.assertEqual(self.run_verify().returncode, 0)
        record = json.load(open(self.record_path(), encoding="utf-8"))
        self.assertEqual(record["verdict"], "PASS")
        self.assertEqual(record["release"]["revision"], "abc1234def")
        promotion = self.run_verify(*self.images(), command="promotion")
        self.assertEqual(promotion.returncode, 0, promotion.stdout + promotion.stderr)
        self.assertIn("promotion: PASS", promotion.stdout)

    def test_a_promotion_with_no_verdict_is_indeterminate(self):
        promotion = self.run_verify(*self.images(), command="promotion")
        self.assertEqual(promotion.returncode, 2, promotion.stdout + promotion.stderr)
        self.assertIn("no verdict exists for this release", promotion.stdout)

    def test_a_promotion_for_different_images_finds_no_verdict(self):
        self.assertEqual(self.run_verify().returncode, 0)
        promotion = self.run_verify("--image", "web=nginx:1.25", "--image", "datastore=nginx:latest",
                                    command="promotion")
        self.assertEqual(promotion.returncode, 2, promotion.stdout + promotion.stderr)

    def test_an_expired_verdict_is_not_accepted(self):
        self.assertEqual(self.run_verify().returncode, 0)
        path = self.record_path()
        record = json.load(open(path, encoding="utf-8"))
        record["expiresAt"] = "2020-01-01T00:00:00Z"
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        promotion = self.run_verify(*self.images(), command="promotion")
        self.assertEqual(promotion.returncode, 2, promotion.stdout + promotion.stderr)
        self.assertIn("expired", promotion.stdout)

    def test_a_failed_release_cannot_be_promoted(self):
        self.platform.logs = [node_log()]
        self.assertEqual(self.run_verify().returncode, 1)
        promotion = self.run_verify(*self.images(), command="promotion")
        self.assertEqual(promotion.returncode, 1, promotion.stdout + promotion.stderr)
        self.assertIn("promotion: FAIL", promotion.stdout)

    def test_hook_mode_writes_no_record_and_says_what_it_cannot_do(self):
        result = subprocess.run([sys.executable, VERIFY, "check", "--chart", self.chart,
                                 "--manifests", self.manifests, "--namespace", "helm-gate-demo",
                                 "--release", "helm-gate", "--revision", "abc1234def",
                                 "--policy", self.policy, "--k8s-api", self.platform.base,
                                 "--metrics-url", self.platform.base, "--logs-url", self.platform.base,
                                 "--mode", "hook", "--wait", "0"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("mode: hook", result.stdout)
        self.assertIn("cannot block one", result.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "verdicts")))


class Sync(Base):
    def application(self, revision="abc1234def", sync="Synced", health="Healthy"):
        return {"status": {"sync": {"status": sync, "revision": revision},
                           "health": {"status": health}}}

    def test_a_synced_healthy_application_at_the_revision_is_verified(self):
        self.platform.application = self.application()
        result = self.run_verify("--argocd-app", "helm-gate")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok   release/revision-is-synced", result.stdout)

    def test_an_application_at_another_revision_fails(self):
        self.platform.application = self.application(revision="9999999aaaa")
        result = self.run_verify("--argocd-app", "helm-gate")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS release/revision-is-synced", result.stdout)
        self.assertIn("is at 9999999aaaa", result.stdout)

    def test_an_unhealthy_application_fails(self):
        self.platform.application = self.application(health="Progressing")
        result = self.run_verify("--argocd-app", "helm-gate")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("health is 'Progressing'", result.stdout)

    def test_a_missing_application_is_indeterminate(self):
        result = self.run_verify("--argocd-app", "helm-gate")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   release/revision-is-synced", result.stdout)


class Windows(Base):
    def test_a_pod_older_than_the_retention_is_indeterminate_not_a_failure(self):
        with open(self.policy, encoding="utf-8") as handle:
            text = handle.read()
        with open(self.policy, "w", encoding="utf-8") as handle:
            handle.write(text.replace("namespacePerRelease: true",
                                      "namespacePerRelease: true\nlogRetentionHours: 1"))
        self.platform.logs = []          # nothing in the store at all
        self.platform.pods = [pod(WEB, "web", started_minutes_ago=180),
                              pod(DATASTORE, "datastore", images={"datastore": "nginx:latest"},
                                  started_minutes_ago=180)]
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("keeps 1 hours", result.stdout)


class Switches(Base):
    def test_policy_source_app_requires_the_policy_inside_the_chart(self):
        result = self.run_verify("--policy-source", "app")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("inside the chart's own tree", result.stdout)

    def test_policy_source_app_marks_the_verdict_self_certified(self):
        inner = os.path.join(self.chart, "policy", "policy.yaml")
        result = self.run_verify("--policy-source", "app", "--policy", inner)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("self-certified", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
