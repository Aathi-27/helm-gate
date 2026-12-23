#!/usr/bin/env python3
"""Check what the chart declares against what the running system actually reports.

This is the post-deploy half of the gate. The checker in checker/check.py judges the rendered
objects before a merge: it can prove that a metrics port is declared and reachable through a
Service, and nothing about whether anything is ever scraped. This runs after the rollout and asks
the live system instead: is there a log line from this pod, is this pod's target up and serving the
declared path, does this pod have its own series, does the exporter's success metric exist, is the
declared alert rule loaded, is every pod in the namespace accounted for by the chart.

Two rules carry the whole design:

  the declaration is data, not evidence. values.yaml says what the app emits; that is only the list
  of questions. Every answer comes from an API: the Kubernetes API, the metrics store, the log
  store, the rules API. Nothing here reads a file and calls it proof.

  an unreadable store is not a pass. A store that times out, refuses, or answers with an error makes
  its requirements INDETERMINATE, and an INDETERMINATE never reads as PASS.

Exit codes, one meaning each, the same four the pre-deploy checker uses:

  0  PASS           every applicable requirement was verified against live evidence
  1  FAIL           something declared is not present or not reporting
  2  INDETERMINATE  something could not be read: a store was unreachable, a permission was missing,
                    no verdict exists for this release. Not a verdict on the app.
  3  ERROR          the verifier itself failed, or the contract/policy is malformed

Two switches exist because two design questions are not decided yet, and building one answer in
silently would hide the choice:

  --mode platform|hook    platform (default) writes a verdict record keyed on the release and a
                          promotion check reads it. hook exits non-zero so an Argo PostSync hook
                          fails the sync; a hook runs after the merge, so it cannot block one.
  --policy-source platform|app
                          platform (default) reads the mandatory classes and exemptions from a file
                          the application does not own. app lets the chart carry its own policy and
                          marks every verdict self-certified.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import yaml

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INDETERMINATE = 2
EXIT_ERROR = 3

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_INDETERMINATE = "INDETERMINATE"

CLASSES = ("vmLogs", "applicationLogs", "vmMetrics", "podMetrics", "applicationMetrics")
WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job")
ANNOTATION = "helm-gate/workload"

# A verdict is a point-in-time statement, so it carries the window it was taken in.
DEFAULT_TTL_MINUTES = 60


# --------------------------------------------------------------------------------------- inputs

def values_of(chart_dir, overrides=()):
    """The chart's values.yaml, with any extra values files merged over it, in order."""
    path = os.path.join(chart_dir, "values.yaml")
    values = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            values = yaml.safe_load(handle) or {}
    for extra in overrides:
        with open(extra, encoding="utf-8") as handle:
            values = deep_merge(values, yaml.safe_load(handle) or {})
    return values


def deep_merge(base, over):
    if not isinstance(base, dict) or not isinstance(over, dict):
        return over if over is not None else base
    out = dict(base)
    for key, value in over.items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def lookup(values, dotted):
    node = values
    for part in str(dotted).split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def digest_of(obj):
    return "sha256:" + hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------- contract

class ContractError(Exception):
    """The contract block is malformed. That is an ERROR: it arrived without a schema."""


def load_contract(values):
    """The chart's statement of what each workload emits, resolved against the chart's values.

    Returns (workloads, problems). A workload missing a class is a problem the caller turns into a
    violated requirement; a workload whose block is the wrong shape raises ContractError, because a
    block nobody validated has to fail loudly rather than be guessed at.
    """
    raw = values.get("contract")
    if raw is None:
        return {}, ["the chart declares no contract block"]
    if not isinstance(raw, dict):
        raise ContractError("contract must be a map, got %s" % type(raw).__name__)
    workloads = raw.get("workloads")
    if not isinstance(workloads, dict) or not workloads:
        return {}, ["contract.workloads is empty: nothing states what the app emits"]

    out = {}
    problems = []
    for name, block in workloads.items():
        if not isinstance(block, dict):
            raise ContractError("contract.workloads.%s must be a map" % name)
        unknown = set(block) - set(CLASSES) - {"exporters", "extraMonitoring"}
        if unknown:
            raise ContractError("contract.workloads.%s has unknown key(s): %s"
                                % (name, ", ".join(sorted(unknown))))
        entry = {"name": name, "missing": [], "classes": {}, "exporters": [], "extraMonitoring": []}
        for klass in CLASSES:
            spec = block.get(klass)
            if spec is None:
                entry["missing"].append(klass)
                continue
            entry["classes"][klass] = validate_class(name, klass, spec, values)
        for i, exporter in enumerate(block.get("exporters") or []):
            entry["exporters"].append(validate_exporter(name, i, exporter, values))
        for i, extra in enumerate(block.get("extraMonitoring") or []):
            entry["extraMonitoring"].append(validate_extra(name, i, extra, values))
        out[name] = entry
    return out, problems


def validate_class(workload, klass, spec, values):
    if not isinstance(spec, dict):
        raise ContractError("contract.workloads.%s.%s must be a map" % (workload, klass))
    if spec.get("exempt"):
        if set(spec) - {"exempt", "reason"}:
            raise ContractError("contract.workloads.%s.%s: an exemption carries only exempt and reason"
                                % (workload, klass))
        if not str(spec.get("reason") or "").strip():
            raise ContractError("contract.workloads.%s.%s is exempt without a reason" % (workload, klass))
        return {"exempt": True, "reason": spec["reason"]}
    if klass in ("vmLogs", "vmMetrics", "podMetrics"):
        if not str(spec.get("collector") or "").strip():
            raise ContractError("contract.workloads.%s.%s.collector is mandatory" % (workload, klass))
        return {"collector": spec["collector"]}
    if klass == "applicationLogs":
        source = spec.get("source")
        if source not in ("container", "file"):
            raise ContractError("contract.workloads.%s.applicationLogs.source must be container or file"
                                % workload)
        if not str(spec.get("startupLine") or "").strip():
            raise ContractError("contract.workloads.%s.applicationLogs.startupLine is mandatory"
                                % workload)
        if source == "file" and not str(spec.get("mountPath") or "").strip():
            raise ContractError("contract.workloads.%s.applicationLogs.source is file but mountPath is empty"
                                % workload)
        return {"source": source, "startupLine": spec["startupLine"],
                "mountPath": spec.get("mountPath"), "sink": spec.get("sink")}
    # applicationMetrics
    port = resolve_ref(values, spec.get("portRef"))
    if port is None:
        raise ContractError("contract.workloads.%s.applicationMetrics.portRef %r does not resolve"
                            % (workload, spec.get("portRef")))
    path = str(spec.get("path") or "")
    if not path.startswith("/"):
        raise ContractError("contract.workloads.%s.applicationMetrics.path must start with /" % workload)
    return {"port": port, "path": path, "interval": spec.get("interval"),
            "sink": spec.get("sink"), "job": spec.get("job")}


def validate_exporter(workload, index, spec, values):
    if not isinstance(spec, dict):
        raise ContractError("contract.workloads.%s.exporters[%d] must be a map" % (workload, index))
    for field in ("name", "container", "successMetric"):
        if not str(spec.get(field) or "").strip():
            raise ContractError("contract.workloads.%s.exporters[%d].%s is mandatory"
                                % (workload, index, field))
    port = resolve_ref(values, spec.get("portRef"))
    if port is None:
        raise ContractError("contract.workloads.%s.exporters[%d].portRef %r does not resolve"
                            % (workload, index, spec.get("portRef")))
    return {"name": spec["name"], "container": spec["container"], "port": port,
            "successMetric": spec["successMetric"]}


def validate_extra(workload, index, spec, values):
    if not isinstance(spec, dict):
        raise ContractError("contract.workloads.%s.extraMonitoring[%d] must be a map" % (workload, index))
    if not str(spec.get("name") or "").strip():
        raise ContractError("contract.workloads.%s.extraMonitoring[%d].name is mandatory"
                            % (workload, index))
    return {"name": spec["name"], "kind": spec.get("kind"), "rule": spec.get("rule"),
            "probeJob": spec.get("probeJob"), "probeMetric": spec.get("probeMetric") or "probe_success"}


def resolve_ref(values, ref):
    """A portRef or pathRef points at another value, so a port is written once."""
    if ref is None:
        return None
    if isinstance(ref, int):
        return ref
    value = lookup(values, ref)
    return value


# --------------------------------------------------------------------------------------- policy

class PolicyError(Exception):
    pass


def load_policy(path, source="platform"):
    if not path:
        raise PolicyError("no policy file: the mandatory classes have to come from somewhere")
    if not os.path.exists(path):
        raise PolicyError("policy file %s does not exist" % path)
    with open(path, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    if not isinstance(raw, dict):
        raise PolicyError("the policy must be a map")
    mandatory = raw.get("mandatory")
    if not isinstance(mandatory, list) or not mandatory:
        raise PolicyError("policy.mandatory must list the classes every workload must declare")
    unknown = [c for c in mandatory if c not in CLASSES]
    if unknown:
        raise PolicyError("policy.mandatory names unknown class(es): %s" % ", ".join(unknown))
    exemptions = []
    for i, item in enumerate(raw.get("exemptions") or []):
        if not isinstance(item, dict):
            raise PolicyError("policy.exemptions[%d] must be a map" % i)
        for field in ("release", "workload", "classes", "owner", "reason", "expires"):
            if not item.get(field):
                raise PolicyError("policy.exemptions[%d].%s is mandatory" % (i, field))
        exemptions.append(item)
    return {
        "revision": str(raw.get("revision") or digest_of(raw)),
        "mandatory": mandatory,
        "imageBinding": raw.get("imageBinding") or "digest",
        "namespacePerRelease": bool(raw.get("namespacePerRelease", True)),
        "collectors": raw.get("collectors") or {},
        "logRetentionHours": raw.get("logRetentionHours"),
        "exemptions": exemptions,
        "source": source,
    }


def exemption_for(policy, release, workload, klass, now):
    """An exemption is a request. It takes effect only where the policy grants it, unexpired."""
    for item in policy["exemptions"]:
        if item["release"] != release or item["workload"] != workload:
            continue
        if klass not in (item["classes"] if isinstance(item["classes"], list) else [item["classes"]]):
            continue
        expires = item["expires"]
        if isinstance(expires, datetime):
            expires_at = expires
        else:
            try:
                expires_at = datetime.strptime(str(expires), "%Y-%m-%d").replace(
                    hour=23, minute=59, second=59, tzinfo=timezone.utc)
            except ValueError:
                return None, "the policy's exemption expiry %r is not a date" % expires
        if expires_at < now:
            return None, "the policy's exemption expired on %s" % expires_at.date().isoformat()
        return item, ""
    return None, "no approved exemption for %s/%s" % (workload, klass)


# ------------------------------------------------------------------------------------ manifests

def helm_binary():
    for candidate in (os.environ.get("HELM"), "helm"):
        if candidate and shutil.which(candidate):
            return candidate
    return None


def load_manifests(chart_dir, sets=(), manifests=None):
    """The objects the release should consist of, rendered from the chart or read from a file.

    The verifier renders the synced revision itself instead of trusting anything the chart stamped:
    a pod spec compared against a render the chart wrote is a pod spec compared against itself.
    """
    if manifests:
        with open(manifests, encoding="utf-8") as handle:
            return [d for d in yaml.safe_load_all(handle) if isinstance(d, dict)]
    helm = helm_binary()
    if not helm:
        raise SourceError("helm is not on PATH and no --manifests file was given, so the release "
                          "could not be rendered")
    argv = [helm, "template", "release", chart_dir]
    for item in sets:
        argv += ["--set", item]
    completed = subprocess.run(argv, capture_output=True, text=True)
    if completed.returncode != 0:
        raise SourceError("helm template exited %d: %s"
                          % (completed.returncode, (completed.stderr or "").strip().splitlines()[-1:]))
    return [d for d in yaml.safe_load_all(completed.stdout) if isinstance(d, dict)]


def workload_annotation(doc):
    meta = ((doc.get("spec") or {}).get("template") or {}).get("metadata") or {}
    return (meta.get("annotations") or {}).get(ANNOTATION)


def rendered_workloads(docs):
    """Contract key -> the rendered pod template it belongs to, by the annotation the chart sets."""
    out = {}
    for doc in docs:
        if doc.get("kind") not in WORKLOAD_KINDS:
            continue
        key = workload_annotation(doc)
        if not key:
            continue
        template = (doc.get("spec") or {}).get("template") or {}
        out[key] = {"kind": doc.get("kind"), "name": (doc.get("metadata") or {}).get("name"),
                    "replicas": (doc.get("spec") or {}).get("replicas", 1),
                    "containers": {c.get("name"): c for c in (template.get("spec") or {}).get("containers") or []},
                    "labels": (template.get("metadata") or {}).get("labels") or {}}
    return out


# ---------------------------------------------------------------------------------- live sources

class SourceError(Exception):
    """A source could not be read. Every requirement that needed it becomes INDETERMINATE."""


class Http:
    def __init__(self, base, token=None, timeout=10):
        self.base = (base or "").rstrip("/")
        self.token = token
        self.timeout = timeout

    def get(self, path, params=None, raw=False):
        if not self.base:
            raise SourceError("no address is configured for this source")
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        if self.token:
            request.add_header("Authorization", "Bearer %s" % self.token)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise SourceError("%s answered HTTP %s" % (self.base + path, exc.code))
        except (urllib.error.URLError, OSError) as exc:
            raise SourceError("%s could not be reached: %s" % (self.base + path, exc))
        if raw:
            return body
        try:
            return json.loads(body) if body.strip().startswith(("{", "[")) else body
        except ValueError as exc:
            raise SourceError("%s returned something that is not JSON: %s" % (self.base + path, exc))


class Kubernetes:
    def __init__(self, base, token=None, timeout=10):
        self.http = Http(base, token, timeout)

    def pods(self, namespace):
        data = self.http.get("/api/v1/namespaces/%s/pods" % namespace)
        if not isinstance(data, dict) or "items" not in data:
            raise SourceError("the Kubernetes API returned no pod list")
        return data["items"]

    def application(self, namespace, name):
        return self.http.get("/apis/argoproj.io/v1alpha1/namespaces/%s/applications/%s"
                             % (namespace, name))


class Metrics:
    """Prometheus-compatible query API. VictoriaMetrics speaks the same one."""

    def __init__(self, base, token=None, timeout=10):
        self.http = Http(base, token, timeout)

    def targets(self):
        data = self.http.get("/api/v1/targets")
        active = (((data or {}).get("data") or {}).get("activeTargets")) or []
        return active

    def query(self, expr):
        data = self.http.get("/api/v1/query", {"query": expr})
        if not isinstance(data, dict) or data.get("status") != "success":
            raise SourceError("the metrics store refused the query %r" % expr)
        return ((data.get("data") or {}).get("result")) or []

    def rules(self):
        data = self.http.get("/api/v1/rules")
        groups = (((data or {}).get("data") or {}).get("groups")) or []
        names = []
        for group in groups:
            for rule in group.get("rules") or []:
                names.append(rule.get("name"))
        return names


class Logs:
    """VictoriaLogs query API: LogsQL, one JSON object per line."""

    def __init__(self, base, token=None, timeout=10, fields=None):
        self.http = Http(base, token, timeout)
        self.fields = fields or {"node": "node_name", "pod": "pod", "namespace": "namespace",
                                 "container": "container", "file": "file", "message": "_msg"}

    def query(self, expr, start, end, limit=5):
        data = self.http.get("/select/logsql/query",
                             {"query": expr, "start": start, "end": end, "limit": limit}, raw=True)
        if not isinstance(data, str):
            raise SourceError("the log store returned something that is not a line stream")
        lines = []
        for line in data.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                lines.append(json.loads(line))
            except ValueError:
                lines.append({"_raw": line})
        return lines


def log_query(field, value):
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return '%s:"%s"' % (field, escaped)


class Sources:
    """Every live read the checks make, in one place, cached per run."""

    def __init__(self, k8s=None, metrics=None, logs=None):
        self.k8s = k8s
        self.metrics = metrics
        self.logs = logs
        self._pods = {}
        self._targets = None
        self._rules = None

    def pods(self, namespace):
        if namespace not in self._pods:
            if not self.k8s:
                raise SourceError("no Kubernetes API address is configured")
            self._pods[namespace] = self.k8s.pods(namespace)
        return self._pods[namespace]

    def targets(self):
        if self._targets is None:
            if not self.metrics:
                raise SourceError("no metrics store address is configured")
            self._targets = self.metrics.targets()
        return self._targets

    def query(self, expr):
        if not self.metrics:
            raise SourceError("no metrics store address is configured")
        return self.metrics.query(expr)

    def rules(self):
        if self._rules is None:
            if not self.metrics:
                raise SourceError("no metrics store address is configured")
            self._rules = self.metrics.rules()
        return self._rules

    def logs_query(self, expr, start, end):
        if not self.logs:
            raise SourceError("no log store address is configured")
        return self.logs.query(expr, start, end)


def live_pods(sources, namespace):
    """Normalise the pods into what the checks need, and nothing else."""
    out = []
    for item in sources.pods(namespace):
        meta = item.get("metadata") or {}
        spec = item.get("spec") or {}
        status = item.get("status") or {}
        conditions = {c.get("type"): c.get("status") for c in status.get("conditions") or []}
        containers = {c.get("name"): c for c in spec.get("containers") or []}
        ready = conditions.get("Ready") == "True"
        out.append({
            "name": meta.get("name"),
            "uid": meta.get("uid"),
            "node": spec.get("nodeName"),
            "workload": (meta.get("annotations") or {}).get(ANNOTATION),
            "owners": [o.get("kind") for o in meta.get("ownerReferences") or []],
            "images": {name: c.get("image") for name, c in containers.items()},
            "containers": list(containers),
            "ports": {name: [p.get("containerPort") for p in c.get("ports") or []]
                      for name, c in containers.items()},
            "ready": ready,
            "start": parse_time(status.get("startTime")),
            "phase": status.get("phase"),
        })
    return out


def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------------------------------- checks

def result(rid, ok, detail, **extra):
    item = {"id": rid, "ok": ok, "detail": detail, "source": "live"}
    item.update(extra)
    return item


def miss(rid, detail):
    return result(rid, False, detail)


def unknown(rid, detail):
    return result(rid, None, detail)


def target_labels(target):
    return target.get("labels") or {}


def scrape_path(target):
    return urllib.parse.urlparse(str(target.get("scrapeUrl") or "")).path


def series_value(rows):
    """A PromQL result's first sample as a float, or None when the query returned nothing."""
    for row in rows or []:
        value = row.get("value") or row.get("values")
        if isinstance(value, list) and value:
            try:
                return float(value[-1] if not isinstance(value[0], list) else value[-1][1])
            except (TypeError, ValueError, IndexError):
                continue
    return None


def count_query(selector):
    return "count(%s)" % selector


def check_workload(ctx, name, entry, rendered, pods):
    out = []
    policy = ctx["policy"]
    release = ctx["release"]
    now = ctx["now"]
    sources = ctx["sources"]
    namespace = ctx["namespace"]

    for klass in entry["missing"]:
        out.append(miss("contract/%s/%s-is-declared" % (name, klass),
                        "the contract does not declare %s for this workload" % klass))
    if name not in rendered:
        out.append(miss("contract/%s/is-rendered" % name,
                        "the contract declares this workload but the rendered release has no pod "
                        "template annotated %s=%s" % (ANNOTATION, name)))
        return out

    out.extend(check_binding(ctx, name, rendered[name], pods))

    for klass in CLASSES:
        spec = entry["classes"].get(klass)
        if spec is None:
            continue
        if spec.get("exempt"):
            granted, why = exemption_for(policy, release, name, klass, now)
            if granted:
                out.append(result("exempt/%s/%s" % (name, klass), True,
                                  "exempt: %s (owner %s, expires %s)"
                                  % (spec["reason"], granted["owner"], granted["expires"]),
                                  skipped=True))
            else:
                out.append(miss("exempt/%s/%s" % (name, klass),
                                "the contract requests an exemption (%s) but the policy grants none: %s"
                                % (spec["reason"], why)))
            continue
        out.extend(CHECKERS[klass](ctx, name, spec, rendered[name], pods))

    for exporter in entry["exporters"]:
        out.extend(check_exporter(ctx, name, exporter, rendered[name], pods))
    for extra in entry["extraMonitoring"]:
        out.extend(check_extra(ctx, name, extra))
    return out


def check_binding(ctx, name, rendered, pods):
    """The pods have to be the release that was rendered, not merely look like it."""
    out = []
    binding = ctx["policy"]["imageBinding"]
    wanted = {c: str((spec or {}).get("image") or "") for c, spec in rendered["containers"].items()}
    for pod in pods:
        rid = "pods/%s/%s/is-ready" % (name, pod["name"])
        out.append(result(rid, pod["ready"], "the pod is Ready" if pod["ready"]
                          else "the pod is not Ready (phase %r)" % pod["phase"]))
        rid = "binding/%s/%s/image-matches-render" % (name, pod["name"])
        have = pod["images"]
        diffs = ["%s: rendered %r, running %r" % (c, wanted[c], have.get(c))
                 for c in wanted if have.get(c) != wanted[c]]
        extra = [c for c in have if c not in wanted]
        ok = not diffs and not extra
        out.append(result(rid, ok,
                          "the running containers match the render" if ok
                          else "the running pod differs from the render: "
                               + "; ".join(diffs + (["containers not in the render: %s" % ", ".join(extra)]
                                                    if extra else []))))
        rid = "binding/%s/%s/image-is-pinned-by-digest" % (name, pod["name"])
        refs = [r for r in have.values() if r]
        if binding == "digest":
            ok = bool(refs) and all("@sha256:" in r for r in refs)
            out.append(result(rid, ok,
                              "every image is pinned by digest" if ok
                              else "an image is pinned by tag only (%s), so the running pod cannot be "
                                   "bound to the verified image" % ", ".join(refs)))
        else:
            out.append(result(rid, True, "not required: the policy compares tags, not digests",
                              advisory=True))
    return out


def pods_or_note(name, pods):
    """Per-pod checks need pods. One requirement says so, instead of a pile of identical misses."""
    if pods:
        return None
    return miss("pods/%s/is-running" % name, "the contract declares this workload but no pod in the "
                                             "namespace carries its annotation")


def retention_problem(ctx, pod):
    """When the store's retention no longer covers the pod's start, absence proves nothing."""
    hours = ctx["policy"].get("logRetentionHours")
    if not hours or not pod.get("start"):
        return None
    age = (ctx["now"] - pod["start"]).total_seconds() / 3600.0
    if age > float(hours):
        return ("the pod started %.1f hours ago and the log store keeps %s hours, so a missing line "
                "is not evidence of anything" % (age, hours))
    return None


def check_vm_logs(ctx, name, spec, rendered, pods):
    if not pods:
        return [pods_or_note(name, pods)]
    out = []
    collector = ctx["policy"]["collectors"].get(spec["collector"])
    if not collector or collector.get("kind") != "logs":
        return [unknown("logs/%s/vm-logs-are-shipped" % name,
                        "the policy has no log adapter for collector %r, so the platform cannot say "
                        "where its lines land" % spec["collector"])]
    field = collector.get("nodeField") or (ctx["sources"].logs.fields["node"]
                                           if ctx["sources"].logs else "node_name")
    for pod in pods:
        rid = "logs/%s/%s/vm-log-from-node" % (name, pod["name"])
        stale = retention_problem(ctx, pod)
        if stale:
            out.append(unknown(rid, stale))
            continue
        if not pod["node"]:
            out.append(unknown(rid, "the pod has no node name yet"))
            continue
        try:
            lines = ctx["sources"].logs_query(log_query(field, pod["node"]),
                                              iso(pod["start"] or ctx["window_start"]), iso(ctx["now"]))
        except SourceError as exc:
            out.append(unknown(rid, "the log store could not be read: %s" % exc))
            continue
        ok = bool(lines)
        out.append(result(rid, ok, ("%d line(s) from node %s since the pod started" % (len(lines), pod["node"]))
                          if ok else ("no line from node %s since the pod started" % pod["node"])))
    return out


def check_application_logs(ctx, name, spec, rendered, pods):
    if not pods:
        return [pods_or_note(name, pods)]
    out = []
    logs = ctx["sources"].logs
    if not logs:
        return [unknown("logs/%s/application-log-is-readable" % name, "no log store address is configured")]
    fields = logs.fields
    for pod in pods:
        rid = "logs/%s/%s/application-log-startup-line" % (name, pod["name"])
        stale = retention_problem(ctx, pod)
        if stale:
            out.append(unknown(rid, stale))
            continue
        expr = " AND ".join([
            log_query(fields["namespace"], ctx["namespace"]),
            log_query(fields["pod"], pod["name"]),
            log_query(fields["message"], spec["startupLine"]),
        ])
        if spec["source"] == "file":
            expr += " AND " + log_query(fields["file"], spec["mountPath"])
        try:
            lines = ctx["sources"].logs_query(expr, iso(pod["start"] or ctx["window_start"]), iso(ctx["now"]))
        except SourceError as exc:
            out.append(unknown(rid, "the log store could not be read: %s" % exc))
            continue
        ok = bool(lines)
        where = "its own stream" if spec["source"] == "container" else "the stream labelled %s" % spec["mountPath"]
        out.append(result(rid, ok,
                          "the startup line %r is in %s since the pod started" % (spec["startupLine"], where)
                          if ok else
                          "no line matching %r in %s since the pod started"
                          % (spec["startupLine"], where)))
    return out


def check_vm_metrics(ctx, name, spec, rendered, pods):
    if not pods:
        return [pods_or_note(name, pods)]
    out = []
    collector = ctx["policy"]["collectors"].get(spec["collector"])
    if not collector or collector.get("kind") != "metrics":
        return [unknown("metrics/%s/vm-metrics-are-scraped" % name,
                        "the policy has no metrics adapter for collector %r" % spec["collector"])]
    job = collector.get("job") or spec["collector"]
    node_label = collector.get("nodeLabel") or "instance"
    for pod in pods:
        rid = "metrics/%s/%s/vm-metrics-node-target-up" % (name, pod["name"])
        if not pod["node"]:
            out.append(unknown(rid, "the pod has no node name yet"))
            continue
        try:
            targets = [t for t in ctx["sources"].targets()
                       if target_labels(t).get("job") == job
                       and str(target_labels(t).get(node_label, "")).split(":")[0] == pod["node"]]
            up = [t for t in targets if t.get("health") == "up"]
            samples = ctx["sources"].query(count_query('{job="%s", %s=~"%s.*"}' % (job, node_label, pod["node"])))
        except SourceError as exc:
            out.append(unknown(rid, "the metrics store could not be read: %s" % exc))
            continue
        ok = bool(up) and (series_value(samples) or 0) > 0
        out.append(result(rid, ok,
                          "node exporter's target for node %s is up and has samples" % pod["node"]
                          if ok else
                          "no up target with samples for node %s in job %s" % (pod["node"], job)))
    return out


def check_pod_metrics(ctx, name, spec, rendered, pods):
    if not pods:
        return [pods_or_note(name, pods)]
    out = []
    collector = ctx["policy"]["collectors"].get(spec["collector"])
    if not collector or collector.get("kind") != "metrics":
        return [unknown("metrics/%s/pod-metrics-are-scraped" % name,
                        "the policy has no metrics adapter for collector %r" % spec["collector"])]
    metric = collector.get("podMetric") or "kube_pod_info"
    for pod in pods:
        rid = "metrics/%s/%s/pod-metrics-series" % (name, pod["name"])
        if not pod["uid"]:
            out.append(unknown(rid, "the pod has no UID"))
            continue
        selector = '%s{namespace="%s", pod="%s", uid="%s"}' % (metric, ctx["namespace"], pod["name"], pod["uid"])
        try:
            rows = ctx["sources"].query(count_query(selector))
        except SourceError as exc:
            out.append(unknown(rid, "the metrics store could not be read: %s" % exc))
            continue
        ok = (series_value(rows) or 0) > 0
        out.append(result(rid, ok,
                          "%s carries a series for this pod's UID" % metric if ok
                          else "no %s series for this pod's UID %s" % (metric, pod["uid"])))
    return out


def check_application_metrics(ctx, name, spec, rendered, pods):
    if not pods:
        return [pods_or_note(name, pods)]
    out = []
    for pod in pods:
        rid = "metrics/%s/%s/application-metrics-target-up" % (name, pod["name"])
        try:
            candidates = [t for t in ctx["sources"].targets()
                          if target_labels(t).get("pod") == pod["name"]
                          and target_labels(t).get("namespace") == ctx["namespace"]]
            matching = [t for t in candidates
                        if scrape_path(t) == spec["path"] and port_in_url(t, spec["port"])]
            up = [t for t in matching if t.get("health") == "up"]
        except SourceError as exc:
            out.append(unknown(rid, "the metrics store could not be read: %s" % exc))
            continue
        if not candidates:
            out.append(miss(rid, "no scrape target selects this pod, so its %s endpoint is never read"
                            % spec["path"]))
            continue
        if not matching:
            seen = sorted({"%s%s" % (scrape_path(t), port_in_url(t, None)) for t in candidates})
            out.append(miss(rid, "a target selects this pod but none reads port %s at %s (seen: %s)"
                            % (spec["port"], spec["path"], ", ".join(seen))))
            continue
        out.append(result(rid, bool(up),
                          "the target for this pod is up, on port %s at %s" % (spec["port"], spec["path"])
                          if up else "the target for this pod is %s" % (up or matching)[0].get("health")))
        rid_series = "metrics/%s/%s/application-metrics-have-series" % (name, pod["name"])
        selector = '{namespace="%s", pod="%s", __name__!=""}' % (ctx["namespace"], pod["name"])
        try:
            rows = ctx["sources"].query(count_query(selector))
        except SourceError as exc:
            out.append(unknown(rid_series, "the metrics store could not be read: %s" % exc))
            continue
        ok = (series_value(rows) or 0) > 0
        out.append(result(rid_series, ok,
                          "the store holds series scraped from this pod" if ok
                          else "the store holds no series for this pod"))
    return out


def port_in_url(target, port):
    parsed = urllib.parse.urlparse(str(target.get("scrapeUrl") or ""))
    try:
        found = parsed.port
    except ValueError:
        found = None
    if port is None:
        return found
    return found == int(port)


def check_exporter(ctx, name, exporter, rendered, pods):
    if not pods:
        return []
    out = []
    for pod in pods:
        rid = "exporters/%s/%s/%s-container-present" % (name, exporter["name"], pod["name"])
        present = exporter["container"] in pod["containers"]
        out.append(result(rid, present,
                          "container %s is in the live pod spec" % exporter["container"] if present
                          else "container %s is not in the live pod spec" % exporter["container"]))
        rid_metric = "exporters/%s/%s/%s-success-metric" % (name, exporter["name"], pod["name"])
        selector = '%s{pod="%s"}' % (exporter["successMetric"], pod["name"])
        try:
            rows = ctx["sources"].query(count_query(selector))
        except SourceError as exc:
            out.append(unknown(rid_metric, "the metrics store could not be read: %s" % exc))
            continue
        ok = (series_value(rows) or 0) > 0
        out.append(result(rid_metric, ok,
                          "the success metric %s is present for this pod" % exporter["successMetric"]
                          if ok else
                          "the success metric %s is absent for this pod" % exporter["successMetric"]))
    return out


def check_extra(ctx, name, extra):
    out = []
    if extra.get("rule"):
        rid = "monitoring/%s/%s-rule-loaded" % (name, extra["name"])
        try:
            names = ctx["sources"].rules()
        except SourceError as exc:
            out.append(unknown(rid, "the rules API could not be read: %s" % exc))
            names = None
        if names is not None:
            ok = extra["rule"] in names
            out.append(result(rid, ok, "rule %s is loaded" % extra["rule"] if ok
                              else "rule %s is not loaded" % extra["rule"]))
    if extra.get("probeJob"):
        rid = "monitoring/%s/%s-probe-succeeds" % (name, extra["name"])
        selector = '%s{job="%s"}' % (extra["probeMetric"], extra["probeJob"])
        try:
            rows = ctx["sources"].query(selector)
        except SourceError as exc:
            out.append(unknown(rid, "the metrics store could not be read: %s" % exc))
            return out
        value = series_value(rows)
        ok = value is not None and value >= 1
        out.append(result(rid, ok, "the probe for this workload reports success" if ok
                          else "the probe for this workload reports %r" % value))
    return out


CHECKERS = {
    "vmLogs": check_vm_logs,
    "applicationLogs": check_application_logs,
    "vmMetrics": check_vm_metrics,
    "podMetrics": check_pod_metrics,
    "applicationMetrics": check_application_metrics,
}


def iso(value):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------- the namespace, and the release

def check_namespace(ctx, contract, rendered, pods):
    """Every pod in the namespace has to resolve to a workload the chart renders."""
    if not ctx["policy"]["namespacePerRelease"]:
        return [unknown("namespace/pods-are-accounted-for",
                        "the policy does not guarantee one release per namespace, so scoping by the "
                        "release's labels would drop exactly the unlabelled pods this check exists for")]
    out = []
    for pod in pods:
        rid = "namespace/%s/is-accounted-for" % pod["name"]
        workload = pod["workload"]
        if not workload:
            out.append(miss(rid, "the pod carries no %s annotation, so no contract entry covers it"
                            % ANNOTATION))
        elif workload not in contract:
            out.append(miss(rid, "the pod is annotated %s=%s, which no contract entry matches"
                            % (ANNOTATION, workload)))
        elif workload not in rendered:
            out.append(miss(rid, "the pod is annotated %s=%s but the rendered release has no such workload"
                            % (ANNOTATION, workload)))
        elif not pod["owners"]:
            out.append(miss(rid, "the pod has no owner reference, so it does not resolve to a rendered "
                                 "workload"))
        else:
            out.append(result(rid, True, "annotated %s=%s, owned by %s"
                              % (ANNOTATION, workload, ", ".join(pod["owners"]))))
    return out


def check_release(ctx):
    rid = "release/revision-is-synced"
    if not ctx["argocd_app"]:
        return [result(rid, True, "not checked: no Argo Application was named, so nothing proves the "
                                  "running pods are this revision", skipped=True)]
    try:
        app = ctx["sources"].k8s.application(ctx["argocd_namespace"], ctx["argocd_app"])
    except SourceError as exc:
        return [unknown(rid, "the Application could not be read: %s" % exc)]
    status = (app or {}).get("status") or {}
    sync = status.get("sync") or {}
    health = status.get("health") or {}
    revision = str(sync.get("revision") or "")
    wanted = str(ctx["revision"] or "")
    problems = []
    if sync.get("status") != "Synced":
        problems.append("sync is %r" % sync.get("status"))
    if health.get("status") != "Healthy":
        problems.append("health is %r" % health.get("status"))
    if wanted and revision and not (revision.startswith(wanted) or wanted.startswith(revision)):
        problems.append("the Application is at %s, not %s" % (revision[:12], wanted[:12]))
    if problems:
        return [miss(rid, "; ".join(problems))]
    return [result(rid, True, "the Application is Synced and Healthy at %s" % revision[:12])]


# ---------------------------------------------------------------------------- the verdict record

def contract_hash(values):
    return digest_of(values.get("contract"))


def release_key(namespace, release, revision, c_hash, policy_revision, images):
    return digest_of({"namespace": namespace, "release": release, "revision": revision,
                      "contract": c_hash, "policy": policy_revision,
                      "images": {k: sorted(v) for k, v in images.items()}})


def record_path(directory, key):
    return os.path.join(directory, key.replace("sha256:", "") + ".json")


def write_record(directory, record):
    os.makedirs(directory, exist_ok=True)
    path = record_path(directory, record["key"])
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path


def images_of(pods, contract_keys):
    images = {key: set() for key in contract_keys}
    for pod in pods:
        if pod["workload"] in images:
            for ref in pod["images"].values():
                if ref:
                    images[pod["workload"]].add(ref)
    return {k: sorted(v) for k, v in images.items()}


# --------------------------------------------------------------------------------------- rollout

def wait_for_pods(sources, namespace, contract, deadline_seconds):
    """The rollout window: give the pods until the deadline to be ready, then judge anyway."""
    deadline = time.time() + max(0, deadline_seconds)
    while True:
        try:
            pods = live_pods(sources, namespace)
        except SourceError:
            pods = []
        keys = {p["workload"] for p in pods if p["ready"]}
        if all(k in keys for k in contract) or time.time() >= deadline:
            return pods
        time.sleep(2)


# ---------------------------------------------------------------------------------------- report

def summarise(results):
    hard = [r for r in results if not r.get("advisory")]
    failed = [r for r in hard if r["ok"] is False]
    unknown_rows = [r for r in hard if r["ok"] is None]
    skipped = [r for r in hard if r.get("skipped")]
    if failed:
        verdict = VERDICT_FAIL
    elif unknown_rows:
        verdict = VERDICT_INDETERMINATE
    else:
        verdict = VERDICT_PASS
    return {"verdict": verdict, "hard": hard, "failed": failed, "unknown": unknown_rows,
            "skipped": skipped}


def print_report(summary, ctx, record_path_value=None, policy=None):
    verdict = summary["verdict"]
    hard, failed, unknown_rows, skipped = (summary["hard"], summary["failed"],
                                           summary["unknown"], summary["skipped"])
    verified = [r for r in hard if r["ok"] is True and not r.get("skipped")]
    if verdict == VERDICT_PASS:
        print("verdict: PASS (%d requirement(s) verified against live evidence, %d exempt)"
              % (len(verified), len(skipped)))
    elif verdict == VERDICT_FAIL:
        print("verdict: FAIL (%d of %d requirement(s) declared but not present or not reporting)"
              % (len(failed), len(hard)))
    else:
        print("verdict: INDETERMINATE (nothing was decided: %d requirement(s) could not be read)"
              % len(unknown_rows))
    width = max([len(r["id"]) for r in hard] + [40]) + 2
    for item in hard:
        if item["ok"] is True and item.get("skipped"):
            mark = "skip"
        elif item["ok"] is True:
            mark = "ok"
        elif item["ok"] is False:
            mark = "MISS"
        else:
            mark = "??"
        print("  %-4s %-*s %s" % (mark, width, item["id"], item["detail"]))
    print("  %d requirement(s): %d verified, %d exempt (not verified), %d violated, %d unknown"
          % (len(hard), len(verified), len(skipped), len(failed), len(unknown_rows)))
    print("  release: %s/%s at %s, contract %s, policy %s"
          % (ctx["namespace"], ctx["release"], (ctx["revision"] or "unknown")[:12],
             contract_hash(ctx["values"])[:19], ctx["policy"]["revision"]))
    if policy and policy.get("source") == "app":
        print("  self-certified: the policy came from the application's own tree, so the app could "
              "have written itself the rules it is judged by")
    if record_path_value:
        print("  record: %s (valid for %d minutes)" % (record_path_value, ctx["ttl_minutes"]))


# ------------------------------------------------------------------------------------------- main

class Parser(argparse.ArgumentParser):
    """Bad arguments are a verifier error, not an INDETERMINATE verdict."""

    def error(self, message):
        self.print_usage(sys.stderr)
        print("verdict: ERROR (the verifier was called wrongly: %s)" % message)
        raise SystemExit(EXIT_ERROR)


def read_token(path):
    if not path:
        return None
    with open(path, encoding="utf-8") as handle:
        return handle.read().strip()


def build_sources(args):
    k8s = Kubernetes(args.k8s_api, read_token(args.k8s_token_file)) if args.k8s_api else None
    metrics = Metrics(args.metrics_url, read_token(args.metrics_token_file)) if args.metrics_url else None
    logs = Logs(args.logs_url, read_token(args.logs_token_file)) if args.logs_url else None
    return Sources(k8s, metrics, logs)


def cmd_check(args):
    try:
        values = values_of(args.chart, args.values)
    except (OSError, yaml.YAMLError) as exc:
        print("verdict: ERROR (the chart's values could not be read: %s)" % exc)
        return EXIT_ERROR
    try:
        contract, problems = load_contract(values)
    except ContractError as exc:
        print("verdict: ERROR (the contract is malformed: %s)" % exc)
        return EXIT_ERROR
    try:
        policy = load_policy(args.policy, args.policy_source)
    except PolicyError as exc:
        print("verdict: ERROR (the policy could not be read: %s)" % exc)
        return EXIT_ERROR

    if args.policy_source == "app":
        chart_root = os.path.abspath(args.chart)
        policy_path = os.path.abspath(args.policy)
        if not policy_path.startswith(chart_root + os.sep):
            print("verdict: ERROR (--policy-source app means the policy lives inside the chart's own "
                  "tree, and %s does not" % args.policy)
            return EXIT_ERROR

    try:
        docs = load_manifests(args.chart, args.sets, args.manifests)
    except SourceError as exc:
        print("verdict: INDETERMINATE (nothing was checked: %s)" % exc)
        return EXIT_INDETERMINATE

    sources = build_sources(args)
    try:
        pods = wait_for_pods(sources, args.namespace, contract, args.wait)
    except SourceError as exc:
        print("verdict: INDETERMINATE (nothing was checked: %s)" % exc)
        return EXIT_INDETERMINATE

    now = datetime.now(timezone.utc)
    ctx = {"values": values, "contract": contract, "policy": policy, "sources": sources,
           "namespace": args.namespace, "release": args.release, "revision": args.revision,
           "now": now, "window_start": now - timedelta(minutes=args.window_minutes),
           "argocd_app": args.argocd_app, "argocd_namespace": args.argocd_namespace,
           "ttl_minutes": args.ttl}

    rendered = rendered_workloads(docs)
    results = []
    for problem in problems:
        results.append(miss("contract/is-present", problem))
    for name, entry in contract.items():
        results.extend(check_workload(ctx, name, entry, rendered, [p for p in pods if p["workload"] == name]))
    results.extend(check_namespace(ctx, contract, rendered, pods))
    results.extend(check_release(ctx))

    summary = summarise(results)
    record_file = None
    if args.mode == "platform" or args.verdict_dir:
        images = images_of(pods, contract)
        key = release_key(args.namespace, args.release, args.revision or "", contract_hash(values),
                          policy["revision"], images)
        record = {"schema": 1, "key": key, "verdict": summary["verdict"],
                  "writtenAt": iso(now),
                  "expiresAt": iso(now + timedelta(minutes=args.ttl)),
                  "release": {"namespace": args.namespace, "release": args.release,
                              "revision": args.revision, "contract": contract_hash(values),
                              "policy": policy["revision"], "images": images},
                  "requirements": [{"id": r["id"], "ok": r["ok"], "detail": r["detail"]}
                                   for r in summary["hard"]]}
        record_file = write_record(args.verdict_dir or "verdicts", record)

    if args.json:
        print(json.dumps({"verdict": summary["verdict"],
                          "requirements": summary["hard"],
                          "record": record_file,
                          "release": {"namespace": args.namespace, "release": args.release,
                                      "revision": args.revision}}, indent=2, sort_keys=True))
    else:
        print_report(summary, ctx, record_file, policy)
        if args.mode == "hook":
            print("  mode: hook. A failing hook fails the Argo sync, but a hook runs after the merge, "
                  "so it cannot block one.")

    if summary["verdict"] == VERDICT_FAIL:
        return EXIT_FAIL
    if summary["verdict"] == VERDICT_INDETERMINATE:
        return EXIT_INDETERMINATE
    return EXIT_PASS


def cmd_promotion(args):
    """The check a production promotion reads. No cluster access: it reads the verdict record."""
    try:
        values = values_of(args.chart, args.values)
    except (OSError, yaml.YAMLError) as exc:
        print("promotion: INDETERMINATE (the chart's values could not be read: %s)" % exc)
        return EXIT_INDETERMINATE
    try:
        policy = load_policy(args.policy, args.policy_source)
    except PolicyError as exc:
        print("promotion: ERROR (the policy could not be read: %s)" % exc)
        return EXIT_ERROR
    if not args.image:
        print("promotion: INDETERMINATE (no --image was given, so the images this promotion would "
              "deploy are unknown and no verdict can be matched to them)")
        return EXIT_INDETERMINATE
    images = {}
    for item in args.image:
        name, _, ref = item.partition("=")
        images.setdefault(name, []).append(ref)
    images = {k: sorted(v) for k, v in images.items()}
    key = release_key(args.namespace, args.release, args.revision or "", contract_hash(values),
                      policy["revision"], images)
    path = record_path(args.verdict_dir, key)
    if not os.path.exists(path):
        print("promotion: INDETERMINATE (no verdict exists for this release: %s)" % path)
        print("  a release with no verdict is not a release that passed")
        return EXIT_INDETERMINATE
    with open(path, encoding="utf-8") as handle:
        record = json.load(handle)
    now = datetime.now(timezone.utc)
    expires = parse_time(record.get("expiresAt"))
    if not expires or expires < now:
        print("promotion: INDETERMINATE (the verdict expired at %s)" % record.get("expiresAt"))
        return EXIT_INDETERMINATE
    verdict = record.get("verdict")
    print("promotion: %s (%s, taken %s, expires %s)"
          % (verdict, key[:19], record.get("writtenAt"), record.get("expiresAt")))
    if verdict == VERDICT_PASS:
        return EXIT_PASS
    if verdict == VERDICT_FAIL:
        for item in record.get("requirements") or []:
            if item.get("ok") is False:
                print("  MISS %s  %s" % (item["id"], item["detail"]))
        return EXIT_FAIL
    return EXIT_INDETERMINATE


def build_parser():
    parser = Parser(description="Check a chart's declared signals against the running system.")
    sub = parser.add_subparsers(dest="command")

    check = sub.add_parser("check", help="verify the running release against the chart's contract")
    check.add_argument("--chart", default=".", help="chart directory (the synced revision)")
    check.add_argument("--manifests", help="already-rendered manifests, instead of running helm")
    check.add_argument("--values", action="append", default=[], help="extra values file, repeatable")
    check.add_argument("--set", dest="sets", action="append", default=[], help="helm --set, repeatable")
    check.add_argument("--namespace", required=True)
    check.add_argument("--release", required=True)
    check.add_argument("--revision", help="the git revision the pods should be running")
    check.add_argument("--argocd-app", help="read this Application's sync and health before judging")
    check.add_argument("--argocd-namespace", default="argocd")
    check.add_argument("--k8s-api", help="Kubernetes API base URL")
    check.add_argument("--k8s-token-file")
    check.add_argument("--metrics-url", help="Prometheus or VictoriaMetrics base URL")
    check.add_argument("--metrics-token-file")
    check.add_argument("--logs-url", help="VictoriaLogs base URL")
    check.add_argument("--logs-token-file")
    check.add_argument("--policy", default="policy/policy.yaml")
    check.add_argument("--policy-source", choices=("platform", "app"), default="platform")
    check.add_argument("--mode", choices=("platform", "hook"), default="platform")
    check.add_argument("--verdict-dir")
    check.add_argument("--ttl", type=int, default=DEFAULT_TTL_MINUTES, help="verdict TTL in minutes")
    check.add_argument("--wait", type=int, default=60, help="rollout window in seconds")
    check.add_argument("--window-minutes", type=int, default=15,
                       help="how far back to look when a pod has no start time")
    check.add_argument("--json", action="store_true")
    check.set_defaults(sets=[])

    promotion = sub.add_parser("promotion", help="decide a promotion from a verdict record")
    promotion.add_argument("--chart", default=".")
    promotion.add_argument("--values", action="append", default=[])
    promotion.add_argument("--namespace", required=True)
    promotion.add_argument("--release", required=True)
    promotion.add_argument("--revision")
    promotion.add_argument("--image", action="append", default=[],
                           help="workload=image@sha256:..., repeatable, the images production runs")
    promotion.add_argument("--policy", default="policy/policy.yaml")
    promotion.add_argument("--policy-source", choices=("platform", "app"), default="platform")
    promotion.add_argument("--verdict-dir", default="verdicts")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "promotion":
        return cmd_promotion(args)
    if args.command != "check":
        parser.print_usage(sys.stderr)
        print("verdict: ERROR (name a command: check or promotion)")
        return EXIT_ERROR
    return cmd_check(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        print("verdict: ERROR (the verifier failed before reaching a verdict; this is a bug in the "
              "verifier, not a failure of the app)")
        traceback.print_exc()
        sys.exit(EXIT_ERROR)
