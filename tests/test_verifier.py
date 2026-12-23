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
sys.path.insert(0, os.path.join(ROOT, "verifier"))
import fake_sources  # noqa: E402
from fake_sources import (FakePlatform, app_log, image_digest, node_log,  # noqa: E402
                          node_target, pod, target)
import verify  # noqa: E402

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
          ports:
            - containerPort: 8080
        - name: exporter
          image: nginx/nginx-prometheus-exporter:1.3.0
          ports:
            - containerPort: 9113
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

WEB = "helm-gate-web-7d9f9c-x2k4p"
DATASTORE = "helm-gate-datastore-5c8b7d-qq9zt"
STARTUP = "2026/12/24 00:00:00 [notice] 1#1: start worker process 29"


def stamps_of(chart):
    """The annotations the chart puts on its pod templates, computed the way the verifier does."""
    _, sources = verify.chart_inputs(chart)
    return {name: {"helm-gate/contract-hash": verify.checksum_of(block["contract"]),
                   "helm-gate/config-checksum": verify.checksum_of(block["config"])}
            for name, block in sources.items()}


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
        fake_sources.STAMPS = stamps_of(self.chart)

        self.platform.pods = [pod(WEB, "web"),
                              pod(DATASTORE, "datastore", images={"datastore": "nginx:latest"})]
        self.platform.targets = [node_target(), target(WEB)]
        self.platform.rules = ["ShopHealthProbeFailing", "ShopMetricsEndpointDown"]
        self.platform.logs = [node_log(), app_log(WEB, STARTUP)]

    def tearDown(self):
        self.platform.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_verify(self, *extra, command="check", k8s=True):
        argv = [sys.executable, VERIFY, command,
                "--chart", self.chart,
                "--namespace", "helm-gate-demo",
                "--release", "helm-gate",
                "--revision", "abc1234def",
                "--verdict-dir", self.verdicts,
                "--policy", self.policy]
        if command == "check":
            argv += ["--manifests", self.manifests,
                     "--metrics-url", self.platform.base,
                     "--logs-url", self.platform.base,
                     "--wait", "0"]
            if k8s:
                argv += ["--k8s-api", self.platform.base]
        return subprocess.run(argv + list(extra), capture_output=True, text=True)

    def set_policy(self, old, new):
        with open(self.policy, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn(old, text, "the test's policy edit did not match the file")
        with open(self.policy, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old, new))

    def images(self):
        """The digests the fake kubelet reports, in the form a promotion names them."""
        return ["--image", "web=nginx:latest@" + image_digest("nginx:latest"),
                "--image", "web=nginx/nginx-prometheus-exporter:1.3.0@"
                           + image_digest("nginx/nginx-prometheus-exporter:1.3.0"),
                "--image", "datastore=nginx:latest@" + image_digest("nginx:latest")]

    def write_chart(self, values_text, manifests_text=None):
        """A chart of this test's own, with its own contract and its own stamps."""
        chart = os.path.join(self.tmp, "chart")
        os.makedirs(chart, exist_ok=True)
        with open(os.path.join(chart, "values.yaml"), "w", encoding="utf-8") as handle:
            handle.write(values_text)
        self.chart = chart
        fake_sources.STAMPS = stamps_of(chart)
        if manifests_text is not None:
            with open(self.manifests, "w", encoding="utf-8") as handle:
                handle.write(manifests_text)
        return chart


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

    def test_a_pod_that_becomes_ready_inside_the_window_is_seen(self):
        """The rollout window has to re-read the pod list; a cached first snapshot never sees the
        pod go Ready, so the run would judge a rollout that has not finished."""
        self.platform.pod_sequence = [
            [pod(WEB, "web", ready=False),
             pod(DATASTORE, "datastore", images={"datastore": "nginx:latest"})],
            self.platform.pods,
        ]
        result = self.run_verify("--wait", "6")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the pod is Ready", result.stdout)

    def test_an_unreadable_kubernetes_api_is_indeterminate(self):
        """No Kubernetes read means no pod was checked: five 'no pod carries its annotation' rows
        would be a FAIL on evidence nobody could read."""
        result = self.run_verify(k8s=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("verdict: INDETERMINATE"), result.stdout)
        self.assertIn("could not be read", result.stdout)
        self.assertNotIn("no pod carries its annotation", result.stdout)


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
        self.platform.query_override = lambda expr: 0.0 if "nginx_up" in expr else 1.0
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS exporters/web/nginx/%s-success-metric" % WEB, result.stdout)

    def test_an_exporter_metric_that_reports_zero_fails(self):
        """A count of the series is not the value of the series: nginx_up=0 is a broken exporter."""
        self.platform.query_override = (
            lambda expr: 0.0 if expr.startswith("nginx_up") else 1.0)
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS exporters/web/nginx/%s-success-metric" % WEB, result.stdout)
        self.assertIn("does not report 1", result.stdout)

    def test_the_exporter_metric_must_come_from_this_namespace(self):
        """The selector has to name the namespace: a pod with the same name elsewhere is not this
        release's exporter."""
        self.platform.query_override = (
            lambda expr: (1.0 if 'namespace="helm-gate-demo"' in expr else 0.0)
            if expr.startswith("nginx_up") else 1.0)
        result = self.run_verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("verdict: PASS"), result.stdout)

    def test_a_missing_pod_uid_series_fails(self):
        self.platform.query_override = lambda expr: 0.0 if "kube_pod_info" in expr else 1.0
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS metrics/web/%s/pod-metrics-series" % WEB, result.stdout)

    def test_a_target_with_no_scraped_samples_is_not_application_metrics(self):
        """Any series for the pod used to count, including up and the cAdvisor ones: a target that
        is up but scrapes nothing is not an application metric."""
        self.platform.query_override = (
            lambda expr: 0.0 if expr.startswith("scrape_samples_scraped{job=\"helm-gate-apps\"") else 1.0)
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS metrics/web/%s/application-metrics-samples" % WEB, result.stdout)

    def test_an_application_metric_series_without_the_pod_uid_is_indeterminate(self):
        self.platform.targets = [node_target(), target(WEB, uid="uid-someone-else")]
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("does not carry this pod's UID", result.stdout)

    def test_a_log_line_without_the_pod_uid_is_not_evidence(self):
        self.platform.logs = [node_log(), app_log(WEB, STARTUP, uid="uid-previous-replica")]
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS logs/web/%s/application-log-startup-line" % WEB, result.stdout)

    def test_a_non_json_log_body_is_indeterminate_not_evidence(self):
        """A proxy or login page returned with HTTP 200 used to become '_raw' lines and satisfy
        every log class."""
        self.platform.bodies = {"/select/logsql/query": ("<html><body>sign in</body></html>", 200)}
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("not JSON", result.stdout)
        self.assertNotIn("verdict: PASS", result.stdout)

    def test_a_metrics_store_error_body_is_indeterminate(self):
        self.platform.bodies = {"/api/v1/query": ('{"status":"error","error":"bad_data"}', 200)}
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("refused the query", result.stdout)

    def test_a_metrics_store_targets_error_body_is_indeterminate(self):
        self.platform.bodies = {"/api/v1/targets": ('{"status":"error"}', 200)}
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("not a success result", result.stdout)

    def test_a_neighbouring_node_does_not_satisfy_the_node_metrics(self):
        """The node query used an unanchored regex, so node-1 also matched node-10, and the target's
        own up series counted as a sample."""
        self.platform.targets = [node_target("node-1"), node_target("node-10"), target(WEB)]
        self.platform.query_override = (
            lambda expr: 0.0 if 'instance="node-1:9100"' in expr else 1.0)
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS metrics/web/%s/vm-metrics-node-target-up" % WEB, result.stdout)
        self.assertIn("an up series is not a sample", result.stdout)

    def test_an_unloaded_alert_rule_fails(self):
        self.platform.rules = ["ShopMetricsEndpointDown"]
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS monitoring/web/healthz-rule-loaded", result.stdout)


class Accounting(Base):
    def test_a_pod_owned_by_something_the_release_does_not_render_is_indeterminate(self):
        """A pod that resolves to no rendered controller may be another release sharing the
        namespace: the policy's promise has failed, and that is not a verdict on this app."""
        self.platform.pods.append(pod("stray-1", None, annotations=False))
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   namespace/stray-1/is-accounted-for", result.stdout)
        self.assertIn("not provably the release's alone", result.stdout)

    def test_a_pod_of_a_rendered_controller_without_its_annotation_fails(self):
        self.platform.pods.append(pod("helm-gate-web-7d9f9c-zzz11", None, annotations=False))
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS namespace/helm-gate-web-7d9f9c-zzz11/is-accounted-for", result.stdout)
        self.assertIn("carries no helm-gate/workload annotation", result.stdout)

    def test_a_bare_pod_with_no_controller_is_indeterminate(self):
        self.platform.pods.append(pod("bare-1", "billing", owners=[]))
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("the pod's controller is no controller", result.stdout)

    def test_a_pod_annotated_with_another_workload_than_its_controller_fails(self):
        self.platform.pods.append(pod("helm-gate-datastore-5c8b7d-zzz11", "web",
                                      images={"web": "nginx:latest"}))
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("annotated helm-gate/workload=web but its controller is the rendered datastore",
                      result.stdout)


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

    def test_the_mandatory_list_decides_what_a_missing_class_costs(self):
        """policy.mandatory was loaded and never read: every workload had to declare all five
        whatever the policy said."""
        chart_values = ("contract:\n  workloads:\n    web:\n      vmLogs:\n"
                        "        collector: fluent-bit\n")
        self.write_chart(chart_values)
        self.set_policy("  - applicationLogs\n  - vmMetrics\n  - podMetrics\n"
                        "  - applicationMetrics\n", "")
        self.platform.pods = [pod(WEB, "web")]
        self.platform.targets = [node_target()]
        result = self.run_verify("--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = {row["id"]: row for row in json.loads(result.stdout)["requirements"]}
        self.assertIs(rows["contract/web/applicationMetrics-is-declared"]["ok"], True)
        self.assertIn("does not make applicationMetrics mandatory",
                      rows["contract/web/applicationMetrics-is-declared"]["detail"])

        self.set_policy("  - vmLogs\n", "  - vmLogs\n  - applicationMetrics\n")
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS contract/web/applicationMetrics-is-declared", result.stdout)


class Schema(Base):
    def test_an_unknown_key_inside_a_class_is_an_error(self):
        self.write_chart("""contract:
  workloads:
    web:
      vmLogs:
        collector: fluent-bit
      applicationMetrics:
        portRef: app.ports.metrics
        path: /metrics
        probRef: app.ports.http
app:
  ports:
    metrics: 9113
""")
        result = self.run_verify()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("applicationMetrics has unknown key(s): probRef", result.stdout)

    def test_an_extra_monitoring_item_that_checks_nothing_is_an_error(self):
        self.write_chart("""contract:
  workloads:
    web:
      vmLogs:
        collector: fluent-bit
      extraMonitoring:
        - name: artifactory
          kind: metrics
""")
        result = self.run_verify()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("names neither a rule nor a probeJob", result.stdout)

    def test_a_port_no_container_exposes_is_a_failure(self):
        """A portRef that resolves to a number is not a port the app listens on."""
        self.write_chart("""contract:
  workloads:
    web:
      vmLogs:
        collector: fluent-bit
      applicationMetrics:
        portRef: app.ports.metrics
        path: /metrics
app:
  ports:
    metrics: 9113
""", manifests_text="""apiVersion: apps/v1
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
          ports:
            - containerPort: 8080
""")
        self.platform.pods = [pod(WEB, "web", images={"web": "nginx:latest"})]
        self.platform.targets = [node_target(), target(WEB)]
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS contract/web/applicationMetrics-port-is-exposed", result.stdout)


class Binding(Base):
    def test_a_pod_without_the_contract_stamp_is_indeterminate(self):
        """A PASS has to prove the pods are the release that was verified, and a pod that carries
        no contract hash proves nothing."""
        self.platform.pods[0] = pod(WEB, "web", stamps=False)
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   binding/web/%s/contract-hash-matches" % WEB, result.stdout)
        self.assertIn("carries no helm-gate/contract-hash", result.stdout)

    def test_a_pod_stamped_with_another_contract_is_indeterminate(self):
        stamped = dict(fake_sources.STAMPS["web"])
        stamped["helm-gate/contract-hash"] = "0" * 64
        self.platform.pods[0] = pod(WEB, "web", stamps=False)
        self.platform.pods[0]["metadata"]["annotations"].update(stamped)
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("rendered from a different one", result.stdout)

    def test_a_pod_stamped_with_another_configuration_is_indeterminate(self):
        stamped = dict(fake_sources.STAMPS["web"])
        stamped["helm-gate/config-checksum"] = "1" * 64
        self.platform.pods[0] = pod(WEB, "web", stamps=False)
        self.platform.pods[0]["metadata"]["annotations"].update(stamped)
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   binding/web/%s/config-checksum-matches" % WEB, result.stdout)

    def test_the_chart_stamps_the_hashes_the_verifier_recomputes(self):
        """The two sides hash the same values tree the same way. If they drift apart every run
        becomes INDETERMINATE, so the canonical form is pinned here as well as in the chart."""
        values = verify.values_of(ROOT)
        self.assertEqual(verify.checksum_of({"b": 1, "a": "x"}), verify.checksum_of({"a": "x", "b": 1}))
        self.assertEqual(verify.go_json({"a": "<&>"}), '{"a":"\\u003c\\u0026\\u003e"}')
        self.assertEqual(verify.checksum_of(values["contract"])[:8], "8d3d3230")

    def test_a_pod_running_a_different_image_is_indeterminate_not_a_failure(self):
        """A mismatch means the pod is not provably the verified release. That is not the app
        failing a requirement, so it is INDETERMINATE."""
        self.platform.pods[0]["spec"]["containers"][0]["image"] = "nginx:1.25"
        result = self.run_verify()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("??   binding/web/%s/image-matches-render" % WEB, result.stdout)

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

    def test_a_workload_with_three_declared_replicas_is_not_verified_by_one_pod(self):
        with open(self.manifests, "w", encoding="utf-8") as handle:
            handle.write(MANIFESTS.replace("  replicas: 1\n  template:\n    metadata:\n"
                                           "      annotations:\n        helm-gate/workload: web",
                                           "  replicas: 3\n  template:\n    metadata:\n"
                                           "      annotations:\n        helm-gate/workload: web"))
        result = self.run_verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("MISS pods/web/replica-count", result.stdout)
        self.assertIn("1 of the 3 declared replica(s) are Ready", result.stdout)


class Render(Base):
    def test_the_render_uses_the_values_files_the_verdict_reads(self):
        """A verdict read from one set of values and a render from another is wrong in both
        directions, so the extra values file has to reach helm too."""
        extra = os.path.join(self.tmp, "extra.yaml")
        with open(extra, "w", encoding="utf-8") as handle:
            handle.write("app:\n  ports:\n    metrics: 9114\n")
        argv = [sys.executable, "-c",
                "import sys; sys.path.insert(0, %r); import verify, json;"
                "docs = verify.load_manifests(%r, (), None, [%r]);"
                "print(json.dumps([d for d in docs if d.get('kind') == 'Deployment']))"
                % (os.path.join(ROOT, "verifier"), ROOT, extra)]
        completed = subprocess.run(argv, capture_output=True, text=True)
        if "helm is not on PATH" in completed.stdout + completed.stderr:
            self.skipTest("helm is not installed, so there is nothing to render")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        deployments = json.loads(completed.stdout)
        annotated = [d["spec"]["template"]["metadata"]["annotations"]["prometheus.io/port"]
                     for d in deployments
                     if d["metadata"]["name"].endswith("-web")]
        self.assertEqual(annotated, ["9114"], completed.stdout)


class Record(Base):
    def record_path(self):
        files = [os.path.join(self.verdicts, n) for n in os.listdir(self.verdicts)]
        self.assertEqual(len(files), 1, files)
        return files[0]

    def test_a_passing_run_writes_a_record_a_promotion_accepts(self):
        self.assertEqual(self.run_verify().returncode, 0)
        record = json.load(open(self.record_path(), encoding="utf-8"))
        self.assertEqual(record["verdict"], "PASS")
        self.assertEqual(record["release"]["revision"], "abc1234def")
        self.assertTrue(all(d.startswith("sha256:") for digests in record["release"]["digests"].values()
                            for d in digests))
        promotion = self.run_verify(*self.images(), command="promotion")
        self.assertEqual(promotion.returncode, 0, promotion.stdout + promotion.stderr)
        self.assertIn("promotion: PASS", promotion.stdout)

    def test_a_promotion_with_no_verdict_is_indeterminate(self):
        promotion = self.run_verify(*self.images(), command="promotion")
        self.assertEqual(promotion.returncode, 2, promotion.stdout + promotion.stderr)
        self.assertIn("no verdict exists for this release", promotion.stdout)

    def test_a_promotion_for_different_images_finds_no_verdict(self):
        self.assertEqual(self.run_verify().returncode, 0)
        promotion = self.run_verify("--image", "web=nginx:1.25@" + image_digest("nginx:1.25"),
                                    "--image", "datastore=nginx:latest@" + image_digest("nginx:latest"),
                                    command="promotion")
        self.assertEqual(promotion.returncode, 2, promotion.stdout + promotion.stderr)

    def test_a_promotion_naming_a_tag_cannot_be_matched_to_a_verdict(self):
        """A tag can be pushed again, so a verdict keyed on tags is a verdict on an unknown image."""
        self.assertEqual(self.run_verify().returncode, 0)
        promotion = self.run_verify("--image", "web=nginx:latest",
                                    "--image", "datastore=nginx:latest", command="promotion")
        self.assertEqual(promotion.returncode, 2, promotion.stdout + promotion.stderr)
        self.assertIn("names a tag, not a digest", promotion.stdout)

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

    def test_a_run_with_no_application_says_not_checked_not_exempt(self):
        """A skipped release check used to be counted as an exemption, so the run reported more
        exemptions than the policy granted."""
        result = self.run_verify()
        self.assertIn("2 exempt (not verified), 1 not checked", result.stdout)
        self.assertIn("not checked: no Argo Application was named", result.stdout)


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

    def test_a_self_certified_verdict_says_so_in_its_record_and_at_promotion(self):
        """The mark used to be printed to the terminal and left out of the record, so a promotion
        could read a self-certified PASS as a platform one."""
        inner = os.path.join(self.chart, "policy", "policy.yaml")
        self.assertEqual(self.run_verify("--policy-source", "app", "--policy", inner).returncode, 0)
        files = [os.path.join(self.verdicts, n) for n in os.listdir(self.verdicts)]
        record = json.load(open(files[0], encoding="utf-8"))
        self.assertEqual(record["release"]["policySource"], "app")
        promotion = self.run_verify(*self.images(), command="promotion")
        self.assertEqual(promotion.returncode, 0, promotion.stdout + promotion.stderr)
        self.assertIn("self-certified", promotion.stdout)

    def test_policy_source_app_marks_the_verdict_self_certified(self):
        inner = os.path.join(self.chart, "policy", "policy.yaml")
        result = self.run_verify("--policy-source", "app", "--policy", inner)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("self-certified", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
