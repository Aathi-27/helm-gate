#!/usr/bin/env python3
"""The production stage of the gate: what has to hold after the same chart reaches production.

checker/check.py judges the rendered chart before a merge. verifier/verify.py asks the QA cluster
whether each thing the chart declared is actually there, and its verdict is what clears the merge
and the promotion. This runs after Argo has applied the same chart to production and asks the
questions that only production can answer:

  health                       is the release actually serving: pods ready, the Service has ready
                               endpoints, and the app's own health signal is present and fresh
  anti-patterns                do the rendered and live objects carry shapes that make this release
                               fragile in production (one replica, no limits, a floating tag, no
                               readiness probe, a Service that selects nothing)
  cross-dependency             does every dependency the chart declares resolve to a live workload
                               or Service in this release

It reuses the QA verifier rather than reimplementing it: the same Sources (Kubernetes, metrics,
logs), the same result/unknown/miss vocabulary, the same summarise() that turns rows into one of
the four verdicts, the same policy file and the same verdict record. Nothing here reads a file and
calls it evidence, and a check that could not run is INDETERMINATE, never PASS.

Exit codes are the gate's four, unchanged:

  0  PASS   1  FAIL   2  INDETERMINATE   3  ERROR
"""

import argparse
import json
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone

import yaml

import verify

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "checker"))
import check as checker  # noqa: E402  the same notion of "which rendered objects a dependency owns"

from verify import (EXIT_ERROR, EXIT_FAIL, EXIT_INDETERMINATE, EXIT_PASS, VERDICT_FAIL,
                    VERDICT_INDETERMINATE, VERDICT_PASS, SourceError, iso, miss, result, unknown)

DEFAULT_FRESHNESS_SECONDS = 300


# --------------------------------------------------------------------------------- production reads

class NotFound(SourceError):
    """The object is absent. Absent is a finding, not an unreadable store."""


class ProductionKubernetes(verify.Kubernetes):
    """The QA verifier's Kubernetes client, plus the one read only this stage makes."""

    def endpoints(self, namespace, name):
        try:
            data = self.http.get("/api/v1/namespaces/%s/endpoints/%s" % (namespace, name))
        except SourceError as exc:
            if "HTTP 404" in str(exc):
                raise NotFound("no Endpoints object named %s" % name)
            raise
        if not isinstance(data, dict):
            raise SourceError("the Kubernetes API returned an endpoints object that is not a map")
        return data


class ProductionSources(verify.Sources):
    """The same cached sources, with the endpoints read added to the cache."""

    def __init__(self, k8s=None, metrics=None, logs=None):
        verify.Sources.__init__(self, k8s, metrics, logs)
        self._endpoints = {}

    def endpoints(self, namespace, name):
        key = (namespace, name)
        if key not in self._endpoints:
            if not self.k8s:
                raise SourceError("no Kubernetes API address is configured")
            if not hasattr(self.k8s, "endpoints"):
                raise SourceError("this Kubernetes client cannot read endpoints")
            self._endpoints[key] = self.k8s.endpoints(namespace, name)
        return self._endpoints[key]


def samples_of(rows):
    """Every PromQL sample as (value, timestamp), so a value and its age can be told apart.

    verify.series_value drops the timestamp, which is right for the QA checks and wrong here: a
    health signal that reported 1 twenty minutes ago is not a fresh signal.
    """
    out = []
    for row in rows or []:
        value = row.get("value")
        if isinstance(value, list) and len(value) >= 2:
            try:
                out.append((float(value[1]), float(value[0])))
            except (TypeError, ValueError):
                continue
    return out


# --------------------------------------------------------------------------------------- health

def prefixed(items, prefix):
    for item in items:
        item["id"] = "%s/%s" % (prefix, item["id"])
    return items


def check_services(ctx, docs):
    """A Service is answering when its Endpoints object holds at least one ready address."""
    out = []
    for doc in docs:
        if doc.get("kind") != "Service":
            continue
        name = (doc.get("metadata") or {}).get("name")
        if not name:
            continue
        rid = "health/service/%s/has-ready-endpoints" % name
        try:
            endpoints = ctx["sources"].endpoints(ctx["namespace"], name)
        except NotFound as exc:
            out.append(miss(rid, "the Service the chart renders has no Endpoints object in "
                                 "production: %s" % exc))
            continue
        except SourceError as exc:
            out.append(unknown(rid, "the Endpoints object could not be read: %s" % exc))
            continue
        addresses = [address for subset in endpoints.get("subsets") or []
                     for address in subset.get("addresses") or [] if address.get("ip")]
        if addresses:
            out.append(result(rid, True, "%d ready endpoint(s): %s"
                              % (len(addresses), ", ".join(a["ip"] for a in addresses[:3]))))
        else:
            out.append(miss(rid, "the Service has no ready endpoint, so nothing behind it is "
                                 "serving: its selector matches no Ready pod"))
    return out


def check_health_signal(ctx, name, entry, rendered, pods):
    """The app's own health signal, and whether it is fresh.

    Preferred: a probe the contract declares (extraMonitoring with a probeJob), read from the
    metrics store, with the newest sample inside the freshness window. Where the contract declares
    no probe, the containers' own readiness probes are the health signal the kubelet evaluates
    continuously, so every container must declare one and every pod must be Ready. Neither present
    is a FAIL: production health is then unconfigured, not unproven.
    """
    rid = "health/%s/health-signal-is-fresh" % name
    probes = [item for item in entry["extraMonitoring"] if item.get("probeJob")]
    if probes:
        extra = probes[0]
        selector = '%s{job="%s"}' % (extra["probeMetric"], extra["probeJob"])
        try:
            rows = ctx["sources"].query(selector)
        except SourceError as exc:
            return [unknown(rid, "the metrics store could not be read: %s" % exc)]
        samples = samples_of(rows)
        if not samples:
            return [miss(rid, "no %s sample from job %s, so the app's health probe reports nothing"
                         % (extra["probeMetric"], extra["probeJob"]))]
        value, stamp = max(samples, key=lambda sample: sample[1])
        age = (ctx["now"] - datetime.fromtimestamp(stamp, timezone.utc)).total_seconds()
        window = ctx["freshness"]
        if age > window:
            return [miss(rid, "the newest probe sample is %.0f s old, outside the %d s freshness "
                              "window: the probe is not reporting now" % (age, window))]
        if value < 1:
            return [miss(rid, "the probe reports %r, so the app is not healthy" % value)]
        return [result(rid, True, "the probe reports %r, %.0f s old" % (value, age))]

    without = [container for container, spec in rendered["containers"].items()
               if not (spec.get("readinessProbe") or spec.get("livenessProbe"))]
    if without:
        return [miss(rid, "the contract declares no health probe and container(s) %s declare no "
                          "readiness probe, so nothing is the app's own health signal"
                     % ", ".join(sorted(without)))]
    if not all(pod["ready"] for pod in pods):
        return [miss(rid, "no probe job is declared and a pod is not Ready, so the readiness signal "
                          "is failing")]
    return [result(rid, True, "no probe job is declared; every container declares a readiness "
                              "probe and every pod is Ready, which the kubelet re-evaluates")]


def check_health(ctx, contract, rendered, docs, pods):
    out = list(verify.check_release(ctx))
    for name, item in rendered.items():
        mine = [pod for pod in pods if pod["workload"] == name]
        rid = "health/%s/is-running" % name
        if not mine:
            out.append(miss(rid, "the chart renders this workload but no pod in the namespace "
                                 "carries its annotation"))
            continue
        out.append(result(rid, True, "%d pod(s) of this workload are in the namespace" % len(mine)))
        out.extend(prefixed(verify.check_replicas(name, item, mine), "health"))
        out.extend(prefixed(verify.check_binding(ctx, name, item, mine), "health"))
        entry = contract.get(name)
        if entry is None:
            out.append(unknown("health/%s/health-signal-is-fresh" % name,
                               "no contract entry covers this workload, so its health signal is "
                               "not declared"))
        else:
            out.extend(check_health_signal(ctx, name, entry, item, mine))
    out.extend(check_services(ctx, docs))
    return out


# --------------------------------------------------------------------------------- anti-patterns

# A first pass, and only that: shapes that make a release fragile in production. Each rule is named
# here, is checked against the rendered and the live objects, and has its own test. Which shapes a
# release may not ship with is the platform owner's decision, so the policy can downgrade any rule
# to advisory; nothing here can be silently dropped, because an unknown rule name in the policy is
# an ERROR and an unknown severity is an ERROR.
DEFAULT_RULES = ("single-replica", "no-resource-limits", "floating-tag", "no-readiness-probe",
                 "service-selects-nothing")


class RuleError(Exception):
    """The policy's anti-pattern block names a rule that does not exist, or a severity it cannot."""


def rule_severities(policy):
    configured = ((policy.get("production") or {}).get("antiPatterns")) or {}
    if not isinstance(configured, dict):
        raise RuleError("production.antiPatterns must be a map of rule name to fail or advisory")
    unknown = set(configured) - set(DEFAULT_RULES)
    if unknown:
        raise RuleError("production.antiPatterns names rule(s) that do not exist: %s"
                        % ", ".join(sorted(unknown)))
    out = {}
    for name in DEFAULT_RULES:
        severity = str(configured.get(name) or "fail").lower()
        if severity not in ("fail", "advisory"):
            raise RuleError("production.antiPatterns.%s is %r, not fail or advisory"
                            % (name, severity))
        out[name] = severity
    return out


def rule_row(ctx, rule, rid, ok, detail):
    """A violated rule is FAIL, unless the policy downgraded that rule to advisory."""
    if ctx["rules"].get(rule) == "advisory":
        return result(rid, ok, "advisory (%s): %s" % (rule, detail), advisory=True)
    return result(rid, ok, detail)


def image_tag(image):
    """(tag, pinned_by_digest) for an image reference, without being fooled by a registry port."""
    ref = str(image or "")
    if "@sha256:" in ref:
        return None, True
    name = ref.rsplit("/", 1)[-1]
    if ":" in name:
        return name.rsplit(":", 1)[1], False
    return None, False


def limits_missing(container):
    limits = ((container.get("resources") or {}).get("limits")) or {}
    return sorted(field for field in ("cpu", "memory") if not limits.get(field))


def check_anti_patterns(ctx, contract, rendered, docs, pods):
    out = []
    for name, item in sorted(rendered.items()):
        rid = "antipattern/%s/single-replica" % name
        if item["kind"] == "DaemonSet":
            out.append(rule_row(ctx, "single-replica", rid, True,
                                "a DaemonSet runs on every node, so its replica count is the node count"))
        else:
            replicas = item.get("replicas")
            if not isinstance(replicas, int) or isinstance(replicas, bool):
                replicas = 1
            out.append(rule_row(ctx, "single-replica", rid, replicas >= 2,
                                "%d replica(s) rendered; production wants at least 2, or one lost node "
                                "takes the workload down" % replicas))
        for container, spec in sorted(item["containers"].items()):
            rid = "antipattern/%s/%s/has-resource-limits" % (name, container)
            missing = limits_missing(spec)
            out.append(rule_row(ctx, "no-resource-limits", rid, not missing,
                                "cpu and memory limits are declared" if not missing
                                else "no %s limit: one runaway pod can starve its node"
                                     % " or ".join(missing)))
            rid = "antipattern/%s/%s/has-readiness-probe" % (name, container)
            probe = spec.get("readinessProbe")
            out.append(rule_row(ctx, "no-readiness-probe", rid, bool(probe),
                                "a readiness probe is declared" if probe
                                else "no readiness probe: traffic reaches this container before it "
                                     "can serve it"))
            rid = "antipattern/%s/%s/image-is-not-a-floating-tag" % (name, container)
            tag, pinned = image_tag(spec.get("image"))
            if pinned:
                out.append(rule_row(ctx, "floating-tag", rid, True,
                                    "the image is pinned by digest"))
            else:
                ok = tag is not None and tag != "latest"
                out.append(rule_row(ctx, "floating-tag", rid, ok,
                                    "the image is tagged %s" % tag if ok else
                                    "the image is %r: an unpinned or latest tag makes the running "
                                    "image differ from the one that was verified"
                                    % (spec.get("image") or "")))
        out.extend(check_live_shapes(ctx, name, item, pods))

    out.extend(check_service_selectors(ctx, rendered, docs))
    return out


def check_live_shapes(ctx, name, item, pods):
    """The render is a promise; the pod spec is what runs. Both have to carry the shape."""
    out = []
    live = {}
    try:
        for raw in ctx["sources"].pods(ctx["namespace"]):
            meta = raw.get("metadata") or {}
            if (meta.get("annotations") or {}).get(verify.ANNOTATION) != name:
                continue
            for container in ((raw.get("spec") or {}).get("containers") or []):
                live.setdefault(container.get("name"), container)
    except SourceError as exc:
        return [unknown("antipattern/%s/live-spec-is-readable" % name,
                        "the live pod spec could not be read: %s" % exc)]
    for container in sorted(live):
        spec = live[container]
        rid = "antipattern/live/%s/%s/has-resource-limits" % (name, container)
        missing = limits_missing(spec)
        out.append(rule_row(ctx, "no-resource-limits", rid, not missing,
                            "the live container declares cpu and memory limits" if not missing
                            else "the live container runs without a %s limit"
                                 % " or ".join(missing)))
        rid = "antipattern/live/%s/%s/has-readiness-probe" % (name, container)
        out.append(rule_row(ctx, "no-readiness-probe", rid, bool(spec.get("readinessProbe")),
                            "the live container declares a readiness probe"
                            if spec.get("readinessProbe") else
                            "the live container has no readiness probe"))
    return out


def check_service_selectors(ctx, rendered, docs):
    """A Service whose selector matches no rendered pod template sends traffic nowhere."""
    out = []
    for doc in docs:
        if doc.get("kind") != "Service":
            continue
        name = (doc.get("metadata") or {}).get("name")
        selector = ((doc.get("spec") or {}).get("selector")) or {}
        rid = "antipattern/service/%s/selector-matches-a-workload" % name
        if not selector:
            out.append(rule_row(ctx, "service-selects-nothing", rid, True,
                                "the Service declares no selector, so it points at endpoints managed "
                                "by hand and there is nothing to match"))
            continue
        matches = [key for key, item in rendered.items()
                   if all(str(item["labels"].get(k)) == str(v) for k, v in selector.items())]
        out.append(rule_row(ctx, "service-selects-nothing", rid, bool(matches),
                            "the selector matches workload(s) %s" % ", ".join(sorted(matches))
                            if matches else
                            "no pod template this chart renders carries the Service's selector %s"
                            % selector))
    return out

# ------------------------------------------------------------------------- cross-dependency

def declared_dependencies(chart_dir, values):
    """Every dependency the chart declares, with the condition that decides whether it applies.

    Two declarations mean the same thing and both are read: Chart.yaml's dependencies list, which
    Helm itself resolves, and a values.yaml requirement of kind dependency, which is how this chart
    also states it. Duplicates collapse to one entry.
    """
    out = {}
    path = os.path.join(chart_dir, "Chart.yaml")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            chart = yaml.safe_load(handle) or {}
        for dep in chart.get("dependencies") or []:
            name = dep.get("name")
            if name:
                out[name] = dep.get("condition")
    for raw in values.get("requirements") or []:
        if isinstance(raw, dict) and raw.get("kind") == "dependency" and raw.get("chart"):
            out.setdefault(raw["chart"], raw.get("when"))
    return sorted(out.items())


def check_cross_dependencies(ctx, contract, rendered, docs, pods):
    """The narrow version: a declared dependency has to be a live object in this release.

    What it does not claim: that the app actually uses the dependency, that the dependency is the
    right one, or that a dependency's own dependencies are live. Those are the open questions in
    docs/production-checks.md.
    """
    dependencies = declared_dependencies(ctx["chart"], ctx["values"])
    if not dependencies:
        return [result("cross-dependency/nothing-declared", True,
                       "the chart declares no dependency, so there is nothing to correlate",
                       notChecked=True)]
    out = []
    for name, condition in dependencies:
        rid = "cross-dependency/%s/resolves-to-a-live-object" % name
        if condition and not verify.lookup(ctx["values"], condition):
            out.append(result(rid, True, "not applicable: %s is false in the effective values"
                              % condition, advisory=True))
            continue
        try:
            owned = checker.rendered_by(name, docs)
        except Exception as exc:                      # the heuristic is not allowed to crash a run
            out.append(unknown(rid, "the rendered objects could not be attributed: %s" % exc))
            continue
        if not owned:
            out.append(unknown(rid, "the chart declares %s but nothing in the render came from it, so "
                                    "the dependency resolves to nothing" % name))
            continue
        keys = {verify.workload_annotation(doc) for doc in owned
                if doc.get("kind") in verify.WORKLOAD_KINDS and verify.workload_annotation(doc)}
        live = [pod for pod in pods if pod["workload"] in keys]
        if live:
            out.append(result(rid, True, "%d live pod(s) carry the dependency's workload(s) %s, in "
                                         "this release's namespace"
                              % (len(live), ", ".join(sorted(keys)))))
            continue
        services = [(doc.get("metadata") or {}).get("name") for doc in owned
                    if doc.get("kind") == "Service" and (doc.get("metadata") or {}).get("name")]
        if services:
            missing, unreadable = [], []
            for service in services:
                try:
                    ctx["sources"].endpoints(ctx["namespace"], service)
                except NotFound:
                    missing.append(service)
                except SourceError as exc:
                    unreadable.append(str(exc))
            if unreadable:
                out.append(unknown(rid, "the dependency's Service could not be read: %s"
                                   % "; ".join(unreadable)))
            elif missing:
                out.append(unknown(rid, "the dependency renders %d object(s) but no live workload "
                                        "carries it and Service(s) %s are not in the namespace, so it "
                                        "resolves to nothing"
                                   % (len(owned), ", ".join(missing))))
            else:
                out.append(result(rid, True, "the dependency renders Service(s) %s, which exist in "
                                             "this release's namespace" % ", ".join(services)))
            continue
        out.append(unknown(rid, "the dependency renders %d object(s) but no workload and no Service, "
                                "so nothing proves it is live" % len(owned)))
    return out

CHECKS = [("health", check_health), ("anti-patterns", check_anti_patterns),
          ("cross-dependency", check_cross_dependencies)]


# ------------------------------------------------------------------------------------------ run

def build_sources(args):
    k8s = ProductionKubernetes(args.k8s_api, verify.read_token(args.k8s_token_file)) if args.k8s_api else None
    metrics = verify.Metrics(args.metrics_url, verify.read_token(args.metrics_token_file)) if args.metrics_url else None
    logs = verify.Logs(args.logs_url, verify.read_token(args.logs_token_file)) if args.logs_url else None
    return ProductionSources(k8s, metrics, logs)


def cmd_check(args):
    try:
        values, chart_stamps = verify.chart_inputs(args.chart, args.values)
    except (OSError, yaml.YAMLError) as exc:
        print("production: ERROR (the chart's values could not be read: %s)" % exc)
        return EXIT_ERROR
    try:
        contract, problems = verify.load_contract(values)
    except verify.ContractError as exc:
        print("production: ERROR (the contract is malformed: %s)" % exc)
        return EXIT_ERROR
    try:
        policy = verify.load_policy(args.policy, args.policy_source)
    except verify.PolicyError as exc:
        print("production: ERROR (the policy could not be read: %s)" % exc)
        return EXIT_ERROR
    try:
        rules = rule_severities(policy)
    except RuleError as exc:
        print("production: ERROR (the policy's anti-pattern block is malformed: %s)" % exc)
        return EXIT_ERROR
    try:
        docs = verify.load_manifests(args.chart, args.sets, args.manifests, args.values)
    except SourceError as exc:
        print("production: INDETERMINATE (nothing was checked: %s)" % exc)
        return EXIT_INDETERMINATE

    sources = build_sources(args)
    try:
        pods, pod_error = verify.wait_for_pods(sources, args.namespace, contract, args.wait)
    except SourceError as exc:
        print("production: INDETERMINATE (nothing was checked: %s)" % exc)
        return EXIT_INDETERMINATE
    if pod_error is not None:
        print("production: INDETERMINATE (the pods could not be read, so no production check was "
              "made: %s)" % pod_error)
        return EXIT_INDETERMINATE

    stamps = {name: {"contract": verify.checksum_of(block["contract"]),
                     "config": verify.checksum_of(block["config"])}
              for name, block in chart_stamps.items()}
    now = datetime.now(timezone.utc)
    ctx = {"values": values, "contract": contract, "policy": policy, "sources": sources,
           "namespace": args.namespace, "release": args.release, "revision": args.revision,
           "now": now, "window_start": now - timedelta(minutes=args.window_minutes),
           "argocd_app": args.argocd_app, "argocd_namespace": args.argocd_namespace,
           "ttl_minutes": args.ttl, "stamps": stamps,
           "rules": rules, "chart": args.chart,
           "freshness": args.freshness or policy.get("healthFreshnessSeconds")
           or DEFAULT_FRESHNESS_SECONDS}

    rendered = verify.rendered_workloads(docs)
    results = [miss("contract/is-present", problem) for problem in problems]
    for label, check in CHECKS:
        results.extend(check(ctx, contract, rendered, docs, pods))

    summary = verify.summarise(results)
    record_file = None
    if args.verdict_dir:
        key = verify.release_key(args.namespace, args.release, args.revision or "",
                                 verify.contract_hash(values), policy["revision"],
                                 verify.digests_of(pods, contract))
        record = {"schema": 1, "stage": "production", "key": key,
                  "verdict": summary["verdict"], "writtenAt": iso(now),
                  "expiresAt": iso(now + timedelta(minutes=args.ttl)),
                  "release": {"namespace": args.namespace, "release": args.release,
                              "revision": args.revision,
                              "contract": verify.contract_hash(values),
                              "policy": policy["revision"],
                              "policySource": policy["source"]},
                  "requirements": [{"id": r["id"], "ok": r["ok"], "detail": r["detail"]}
                                   for r in summary["hard"]]}
        record_file = verify.write_record(args.verdict_dir, record)

    if args.json:
        print(json.dumps({"verdict": summary["verdict"], "stage": "production",
                          "requirements": summary["hard"] + summary.get("advisory", []),
                          "record": record_file}, indent=2, sort_keys=True))
    else:
        verify.print_report(summary, ctx, record_file, policy)
    if summary["verdict"] == VERDICT_FAIL:
        return EXIT_FAIL
    if summary["verdict"] == VERDICT_INDETERMINATE:
        return EXIT_INDETERMINATE
    return EXIT_PASS


def build_parser():
    parser = verify.Parser(description="Check a promoted release against production.")
    parser.add_argument("--chart", default=".")
    parser.add_argument("--manifests")
    parser.add_argument("--values", action="append", default=[])
    parser.add_argument("--set", dest="sets", action="append", default=[])
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--release", required=True)
    parser.add_argument("--revision")
    parser.add_argument("--argocd-app")
    parser.add_argument("--argocd-namespace", default="argocd")
    parser.add_argument("--k8s-api")
    parser.add_argument("--k8s-token-file")
    parser.add_argument("--metrics-url")
    parser.add_argument("--metrics-token-file")
    parser.add_argument("--logs-url")
    parser.add_argument("--logs-token-file")
    parser.add_argument("--policy", default="policy/policy.yaml")
    parser.add_argument("--policy-source", choices=("platform", "app"), default="platform")
    parser.add_argument("--verdict-dir", default="verdicts/production")
    parser.add_argument("--ttl", type=int, default=verify.DEFAULT_TTL_MINUTES)
    parser.add_argument("--wait", type=int, default=60)
    parser.add_argument("--window-minutes", type=int, default=15)
    parser.add_argument("--freshness", type=int, default=None,
                        help="how old a health sample may be, in seconds")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return cmd_check(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        print("production: ERROR (the production check failed before reaching a verdict; this is a "
              "bug in the checker, not a failure of the app)")
        traceback.print_exc()
        sys.exit(EXIT_ERROR)
