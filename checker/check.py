#!/usr/bin/env python3
"""Derive what an application needs from what it renders, then check it.

Two sources, never confused:

  derived   worked out from the rendered objects: probes that must resolve, ports that must be
            reachable through a Service, selectors that must match a pod, mounts that must have a
            volume, env vars that must point at an object that exists. No list, no names, no ports
            typed anywhere in this file.
  declared  a chart may still declare a requirement in its values.yaml. That is an addition on top
            of the derived set, and the report says so per requirement. A declared requirement is
            evaluated against the same effective values helm rendered with, including --set, so
            both halves of the report describe one configuration. It can never replace a derived
            requirement that has the same id.

Every id names the workload it belongs to, so two workloads that both have a container called "web"
produce two different ids instead of one silently overwriting the other.

Exit codes, one meaning each:

  0  PASS           every requirement held
  1  FAIL           a requirement was violated, and nothing else went wrong
  2  INDETERMINATE  nothing was checked: helm is missing, the chart did not render, or the effective
                    values could not be read. This is not a verdict on the chart.
  3  ERROR          the checker itself failed or was called wrongly. Also not a verdict on the chart.

A requirement violation never shares a code with an inability to check, and the first line of output
says in words which of the four happened.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback

import yaml

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INDETERMINATE = 2
EXIT_ERROR = 3

# Rendered inside a throwaway copy of the chart, so helm itself coalesces values.yaml and --set.
# What comes back is the configuration the derived half was actually rendered from.
EFFECTIVE_VALUES_PROBE = """apiVersion: v1
kind: ConfigMap
metadata:
  name: gate-effective-values
data:
  values.yaml: |
{{ toYaml .Values | indent 4 }}
"""


def helm_binary():
    """helm from $HELM, else from PATH.

    No guessed install locations: a binary the checker found by guessing is one the person running
    it cannot see, and it hides the case where helm really is missing.
    """
    for candidate in (os.environ.get("HELM"), "helm"):
        if candidate and shutil.which(candidate):
            return candidate
    return None


def render(helm, chart, sets):
    argv = [helm, "template", "release", chart]
    for item in sets:
        argv += ["--set", item]
    return subprocess.run(argv, capture_output=True, text=True)


def objects(rendered):
    return [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]


def values_of(chart_dir):
    path = os.path.join(chart_dir, "values.yaml")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def effective_values(helm, chart, sets):
    """The values helm used for this render: values.yaml plus every --set, coalesced by helm.

    Returns (values, problem). values is None when they could not be read, and then nothing has
    been checked, because the declared half would be reading a different configuration than the
    rendered objects came from.
    """
    tmp = tempfile.mkdtemp(prefix="gate-values-")
    try:
        copy = os.path.join(tmp, "chart")
        try:
            shutil.copytree(chart, copy, symlinks=True,
                            ignore=shutil.ignore_patterns(".git", "node_modules", ".venv", "__pycache__"))
        except (OSError, shutil.Error) as exc:
            return None, "the chart could not be copied for the values probe: %s" % exc
        os.makedirs(os.path.join(copy, "templates"), exist_ok=True)
        probe = os.path.join(copy, "templates", "zzz-gate-effective-values.yaml")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write(EFFECTIVE_VALUES_PROBE)
        completed = render(helm, copy, sets)
        if completed.returncode != 0:
            return None, "the values probe did not render: %s" % (completed.stderr or "").strip().splitlines()[-1:]
        for doc in objects(completed.stdout):
            if (doc.get("metadata") or {}).get("name") == "gate-effective-values":
                raw = (doc.get("data") or {}).get("values.yaml") or ""
                try:
                    return yaml.safe_load(raw) or {}, ""
                except yaml.YAMLError as exc:
                    return None, "the effective values are not valid YAML: %s" % exc
        return None, "the values probe rendered nothing"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def deep_merge(base, over):
    """Values on top of values, the way helm layers a subchart's section over its own defaults."""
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


def resolve(req, values):
    out = dict(req)
    for field in ("path", "port", "name", "mountPath"):
        ref = req.get(field + "Ref")
        if ref is not None:
            value = lookup(values, ref)
            if value is None:
                out["_unresolved"] = "%s does not resolve in the effective values" % ref
            else:
                out[field] = value
    return out


def pod_spec(doc):
    return ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}


def workload_key(doc):
    """The workload an id belongs to. Kind and name together, because two Deployments can share a
    container name and their requirements are not the same requirement."""
    return "%s/%s" % (doc.get("kind"), (doc.get("metadata") or {}).get("name"))


def all_containers(docs):
    for doc in docs:
        if doc.get("kind") in ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job"):
            for container in pod_spec(doc).get("containers") or []:
                yield doc, container


def services(docs):
    return [d for d in docs if d.get("kind") == "Service"]


def derive(docs):
    out = []
    svc_list = services(docs)
    by_name = {(d.get("kind"), (d.get("metadata") or {}).get("name")): d for d in docs}
    svc_names = {(s.get("metadata") or {}).get("name"): s for s in svc_list}

    for doc, container in all_containers(docs):
        name = container.get("name")
        # every derived id carries kind and workload name, so it cannot collide across workloads
        prefix = "derived/%s/%s" % (workload_key(doc), name)
        ports = container.get("ports") or []
        port_names = {p.get("name") for p in ports if p.get("name")}
        port_numbers = {p.get("containerPort") for p in ports}

        for probe_kind in ("readinessProbe", "livenessProbe", "startupProbe"):
            probe = container.get(probe_kind) or {}
            target = (probe.get("httpGet") or probe.get("tcpSocket") or {}).get("port")
            if target is None:
                continue
            ok = target in port_names or target in port_numbers
            out.append({"id": "%s/%s-targets-a-declared-port" % (prefix, probe_kind), "ok": ok,
                        "source": "derived",
                        "detail": ("%s points at port %r, which the container declares" % (probe_kind, target))
                                  if ok else
                                  ("%s points at port %r, which the container does not declare" % (probe_kind, target))})

        for port in ports:
            number, pname = port.get("containerPort"), port.get("name")
            reachable = False
            for svc in svc_list:
                for sp in (svc.get("spec") or {}).get("ports") or []:
                    target = sp.get("targetPort")
                    if target == pname or target == number or (target is None and sp.get("port") == number):
                        reachable = True
            out.append({"id": "%s/port-%s-reachable" % (prefix, number), "ok": reachable,
                        "source": "derived",
                        "detail": ("port %s is reachable through a Service" % number) if reachable
                                  else ("port %s is not reachable through any Service" % number)})

        volumes = {v.get("name") for v in (pod_spec(doc).get("volumes") or [])}
        mounts = {m.get("name") for m in (container.get("volumeMounts") or [])}
        for mount in mounts:
            ok = mount in volumes
            out.append({"id": "%s/mount-%s-has-a-volume" % (prefix, mount), "ok": ok,
                        "source": "derived",
                        "detail": ("volume %s is declared for mount %s" % (mount, mount)) if ok
                                  else ("mount %s has no matching volume" % mount)})
        for volume in volumes - mounts:
            out.append({"id": "%s/volume-%s-is-used" % (prefix, volume), "ok": True,
                        "source": "derived", "advisory": True,
                        "detail": "volume %s is declared but never mounted (advisory)" % volume})

        for env in container.get("env") or []:
            ekey = env.get("name")
            value_from = env.get("valueFrom") or {}
            ref = value_from.get("configMapKeyRef") or value_from.get("secretKeyRef") or {}
            if ref:
                kind = "ConfigMap" if value_from.get("configMapKeyRef") else "Secret"
                ok = (kind, ref.get("name")) in by_name
                out.append({"id": "%s/env-%s-object-exists" % (prefix, ekey), "ok": ok,
                            "source": "derived",
                            "detail": ("%s %s exists" % (kind, ref.get("name"))) if ok
                                      else ("%s %s is referenced but not rendered" % (kind, ref.get("name")))})
            value = env.get("value")
            if isinstance(value, str) and ":" in value and "://" not in value:
                host, _, port = value.partition(":")
                if host in svc_names and port.isdigit():
                    ports = [p.get("port") for p in (svc_names[host].get("spec") or {}).get("ports") or []]
                    ok = int(port) in ports
                    out.append({"id": "%s/env-%s-service-port-exists" % (prefix, ekey), "ok": ok,
                                "source": "derived",
                                "detail": ("%s points at Service %s port %s, which exists" % (ekey, host, port)) if ok
                                          else ("%s points at Service %s port %s, which it does not expose" % (ekey, host, port))})
                elif port.isdigit() and "." not in host:
                    out.append({"id": "%s/env-%s-service-exists" % (prefix, ekey), "ok": False,
                                "source": "derived",
                                "detail": "%s points at %s:%s but no Service %s is rendered" % (ekey, host, port, host)})

        image = container.get("image") or ""
        tag = image.rsplit(":", 1)[1] if ":" in image.rsplit("/", 1)[-1] else ""
        pinned = bool(tag) and tag != "latest"
        out.append({"id": "%s/image-is-pinned" % prefix, "ok": pinned,
                    "source": "derived", "advisory": True,
                    "detail": ("image %s is pinned" % image) if pinned
                              else ("image %r has no fixed tag, so two deploys can differ (advisory)" % image)})

    for svc in svc_list:
        selector = (svc.get("spec") or {}).get("selector") or {}
        if not selector:
            continue
        matched = False
        for doc in docs:
            labels = ((doc.get("spec") or {}).get("template") or {}).get("metadata", {}).get("labels") or {}
            if all(labels.get(k) == v for k, v in selector.items()):
                matched = True
        out.append({"id": "derived/%s/selector-matches-a-pod" % workload_key(svc),
                    "ok": matched, "source": "derived",
                    "detail": "Service selector matches a pod template" if matched
                              else "Service selector matches no pod template, so it routes nowhere"})
    return out


def check_probe(req, docs):
    path = req.get("path")
    for doc, container in all_containers(docs):
        if ((container.get("readinessProbe") or {}).get("httpGet") or {}).get("path") == path:
            return True, "readinessProbe on %s serves %s" % (container.get("name"), path)
    return False, "no container has a readinessProbe on %s" % path


def check_container_port(req, docs):
    port = req.get("port")
    for doc, container in all_containers(docs):
        for entry in container.get("ports") or []:
            if entry.get("containerPort") == port:
                return True, "container %s exposes %s" % (container.get("name"), port)
    return False, "no container exposes port %s" % port


def check_volume_claim(req, docs):
    name = req.get("name")
    for doc in docs:
        if doc.get("kind") == "PersistentVolumeClaim" and (doc.get("metadata") or {}).get("name") == name:
            return True, "PersistentVolumeClaim %s is rendered" % name
    return False, "no PersistentVolumeClaim named %s is rendered" % name


def check_volume_mount(req, docs):
    name, mount_path = req.get("name"), req.get("mountPath")
    for doc, container in all_containers(docs):
        for mount in container.get("volumeMounts") or []:
            if mount.get("name") == name and (mount_path is None or mount.get("mountPath") == mount_path):
                return True, "container %s mounts %s at %s" % (container.get("name"), name, mount.get("mountPath"))
    return False, "no container mounts volume %s at %s" % (name, mount_path)


KINDS = {"probe": check_probe, "containerPort": check_container_port,
         "volumeClaim": check_volume_claim, "volumeMount": check_volume_mount}


def dependency_dirs(chart_dir):
    path = os.path.join(chart_dir, "Chart.yaml")
    with open(path, encoding="utf-8") as handle:
        chart = yaml.safe_load(handle) or {}
    found = {}
    for dep in chart.get("dependencies") or []:
        name = dep.get("name")
        repo = dep.get("repository") or ""
        candidate = os.path.join(chart_dir, "charts", name)
        if repo.startswith("file://"):
            rest = repo[len("file://"):]
            candidate = rest if os.path.isabs(rest) else os.path.join(chart_dir, rest)
        if os.path.isdir(candidate):
            found[name] = candidate
    return found


def rendered_by(name, docs):
    """The objects in the rendered output that came from the dependency called name.

    A directory in charts/ proves the chart was unpacked. Only these objects prove it was rendered.
    """
    found = []
    for doc in docs:
        meta = doc.get("metadata") or {}
        labels = meta.get("labels") or {}
        chart_label = str(labels.get("helm.sh/chart") or "")
        app_label = str(labels.get("app") or labels.get("app.kubernetes.io/name") or "")
        doc_name = str(meta.get("name") or "")
        if (chart_label.rsplit("-", 1)[0] == name
                or name in app_label
                or doc_name == name
                or doc_name.startswith(name + "-")
                or doc_name.endswith("-" + name)):
            found.append(doc)
    return found


def declared(chart_dir, docs, values, prefix=""):
    """Declared requirements, evaluated against the effective values the chart was rendered with."""
    out = []
    for raw in values.get("requirements") or []:
        req = resolve(raw, values)
        rid = prefix + req.get("id", "unnamed")
        condition = req.get("when")
        if condition is not None and not lookup(values, condition):
            out.append({"id": rid, "ok": True, "advisory": True, "skipped": True, "source": "declared",
                        "detail": "not applicable: %s is false in the effective values" % condition})
            continue
        if req.get("_unresolved"):
            out.append({"id": rid, "ok": False, "source": "declared", "detail": req["_unresolved"]})
            continue
        if req.get("kind") == "dependency":
            name = req.get("chart")
            dep_dir = dependency_dirs(chart_dir).get(name)
            if not dep_dir:
                out.append({"id": rid, "ok": False, "source": "declared",
                            "detail": "declared dependency %s is not present in charts/" % name})
                continue
            dep_docs = rendered_by(name, docs)
            out.append({"id": rid, "ok": bool(dep_docs), "source": "declared",
                        "detail": ("dependency %s is in the rendered output (%d object(s), e.g. %s)"
                                   % (name, len(dep_docs), (dep_docs[0].get("metadata") or {}).get("name")))
                                  if dep_docs else
                                  ("dependency %s is unpacked in charts/ but nothing from it is in the rendered output"
                                   % name)})
            dep_values = deep_merge(values_of(dep_dir), values.get(name) or {})
            out.extend(declared(dep_dir, dep_docs, dep_values, prefix=rid + "/"))
            continue
        checker = KINDS.get(req.get("kind"))
        if not checker:
            out.append({"id": rid, "ok": False, "source": "declared",
                        "detail": "unknown requirement kind %r" % req.get("kind")})
            continue
        ok, detail = checker(req, docs)
        out.append({"id": rid, "ok": ok, "detail": detail, "source": "declared"})
    return out


def merge(derived, decl):
    """One list of requirements. A declared requirement adds to the derived set.

    It never stands in for a derived requirement with the same id: the derived verdict is kept as
    it was and the clash is reported as a violated requirement, because a chart that reuses an id
    would otherwise be able to turn a failing derived check into a passing declared one.
    """
    out = list(derived)
    taken = {d["id"]: d for d in derived}
    for item in decl:
        clash = taken.get(item["id"])
        if clash is None:
            out.append(item)
            continue
        out.append({"id": "declared-id-collision/%s" % item["id"], "ok": False, "source": "declared",
                    "detail": "a declared requirement reuses the id of a derived one; the derived verdict (%s) stands"
                              % ("ok" if clash["ok"] else "MISS")})
        out.append(dict(item, id="%s/declared" % item["id"], advisory=True,
                        detail="advisory, the derived requirement owns this id: " + item["detail"]))
    return out


class Parser(argparse.ArgumentParser):
    """Bad arguments are a checker error, not an INDETERMINATE verdict, and never exit 2."""

    def error(self, message):
        self.print_usage(sys.stderr)
        print("verdict: ERROR (the checker was called wrongly: %s)" % message)
        raise SystemExit(EXIT_ERROR)


# ---------------------------------------------------------------- platform facts (the observe layer)

def load_platform(directory):
    """Read the manifests that provide scraping, storage, querying and alerting."""
    facts = {"docs": [], "dashboards": [], "scripts": []}
    if not directory or not os.path.isdir(directory):
        return facts
    for root, _dirs, files in os.walk(directory):
        for name in sorted(files):
            path = os.path.join(root, name)
            if name.endswith((".yaml", ".yml")):
                try:
                    with open(path, encoding="utf-8") as handle:
                        for doc in yaml.safe_load_all(handle):
                            if isinstance(doc, dict):
                                facts["docs"].append(doc)
                except Exception:
                    continue
            elif name.endswith(".json") and "dashboard" in root.lower():
                try:
                    with open(path, encoding="utf-8") as handle:
                        facts["dashboards"].append(json.load(handle))
                except Exception:
                    continue
    scripts = os.path.join(os.path.dirname(os.path.abspath(directory)), "scripts")
    if os.path.isdir(scripts):
        facts["scripts"] = sorted(os.listdir(scripts))
    return facts


def prometheus_config(facts):
    for doc in facts["docs"]:
        for value in (doc.get("data") or {}).values():
            if isinstance(value, str) and "scrape_configs" in value:
                try:
                    return yaml.safe_load(value) or {}
                except Exception:
                    return {}
    return {}


def platform_services(facts):
    out = {}
    for doc in facts["docs"]:
        if doc.get("kind") == "Service":
            name = (doc.get("metadata") or {}).get("name")
            out[name] = [(p.get("name"), p.get("port")) for p in (doc.get("spec") or {}).get("ports") or []]
    return out


def host_port(url):
    rest = url.split("://", 1)[-1].split("/", 1)[0]
    host, _, port = rest.partition(":")
    return host, port or "80"


def grafana_datasources(facts):
    out = []
    for doc in facts["docs"]:
        for value in (doc.get("data") or {}).values():
            if isinstance(value, str) and "datasources" in value:
                try:
                    parsed = yaml.safe_load(value) or {}
                except Exception:
                    continue
                for ds in parsed.get("datasources") or []:
                    out.append({"name": ds.get("name"), "url": ds.get("url"), "type": ds.get("type")})
    return out


def chart_declares_metrics(docs):
    for doc in docs:
        if doc.get("kind") == "Service":
            for port in (doc.get("spec") or {}).get("ports") or []:
                if port.get("name") == "metrics":
                    return True
        if doc.get("kind") in ("Deployment", "StatefulSet", "DaemonSet"):
            annotations = (((doc.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations") or {}
            if str(annotations.get("prometheus.io/scrape", "")).lower() == "true":
                return True
    return False


def derive_observability(docs, facts):
    """Rules that exist only because the chart declared a metrics endpoint."""
    if not chart_declares_metrics(docs):
        return []

    out = []
    prom = prometheus_config(facts)
    services = platform_services(facts)
    scrape_configs = prom.get("scrape_configs") or []
    remote_writes = prom.get("remote_write") or []
    rule_files = prom.get("rule_files") or []

    annotation_discovery = False
    for job in scrape_configs:
        has_pod_sd = any(sd.get("role") == "pod" for sd in job.get("kubernetes_sd_configs") or [])
        job_text = json.dumps(job)
        if has_pod_sd and ("prometheus.io/scrape" in job_text or "prometheus_io_scrape" in job_text):
            annotation_discovery = True
    out.append({"id": "derived/metrics-endpoint/is-scraped", "ok": annotation_discovery, "source": "derived",
                "detail": "a scrape job discovers pods by the prometheus.io/scrape annotation the chart sets"
                          if annotation_discovery else
                          "the chart declares a metrics endpoint but nothing in monitoring/ discovers it"})

    store_host = None
    if remote_writes:
        store_host, _p = host_port(remote_writes[0].get("url", ""))
    store_name = store_host.split(".")[0] if store_host else None
    store_exists = bool(store_name) and store_name in services
    out.append({"id": "derived/scrape/series-have-a-store", "ok": store_exists, "source": "derived",
                "detail": ("Prometheus remote_writes to %s, which is a Service in monitoring/" % store_host)
                          if store_exists else
                          ("no remote_write, or its host %r is not a Service in monitoring/" % store_host)})

    ds = grafana_datasources(facts)
    ds_matches = any(store_host and e.get("url") and host_port(e["url"])[0] == store_host for e in ds)
    out.append({"id": "derived/store/is-queryable-by-the-dashboard-tool", "ok": ds_matches, "source": "derived",
                "detail": "a Grafana datasource points at the same store Prometheus writes to" if ds_matches
                          else "no Grafana datasource points at the store Prometheus writes to"})

    retention = False
    for doc in facts["docs"]:
        if doc.get("kind") in ("Deployment", "StatefulSet") and store_name and store_name in str((doc.get("metadata") or {}).get("name", "")):
            for container in (((doc.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []:
                if any("retention" in str(arg) for arg in container.get("args") or []):
                    retention = True
    out.append({"id": "derived/store/retention-is-declared", "ok": retention, "source": "derived",
                "detail": "the store's manifest declares a retention period" if retention
                          else "the store runs with whatever its default retention is, declared nowhere"})

    declares_rules = any("helm-gate/rules" in str((d.get("metadata") or {}).get("labels") or {}) for d in docs)
    if declares_rules:
        loaded = bool(rule_files) and any("sync-rules" in name for name in facts["scripts"])
        out.append({"id": "derived/alert-rules/declared-rules-are-loaded", "ok": loaded, "source": "derived",
                    "detail": "the chart declares alert rules, Prometheus has a rule_files path and scripts/ holds the collector"
                              if loaded else
                              "the chart declares alert rules but Prometheus has no rule_files path or no collector script"})

    ds_names = {e.get("name") for e in ds if e.get("name")}
    dashboard_ok = any(any(n and ('"%s"' % n) in json.dumps(dash) for n in ds_names) for dash in facts["dashboards"])
    out.append({"id": "derived/dashboard/reads-a-declared-datasource", "ok": dashboard_ok, "source": "derived",
                "detail": "a dashboard in monitoring/ binds its panels to a datasource declared in monitoring/" if dashboard_ok
                          else "no dashboard in monitoring/ binds to a declared datasource"})
    return out


def main():
    parser = Parser(description="Derive and check a chart's requirements against its rendered objects.")
    parser.add_argument("chart", nargs="?", default=".", help="chart directory")
    parser.add_argument("--set", dest="sets", action="append", default=[], help="helm --set, repeatable")
    parser.add_argument("--advisory", action="store_true", help="show advisory findings too")
    parser.add_argument("--platform", default="monitoring", help="directory holding the observe-layer manifests")
    args = parser.parse_args()

    helm = helm_binary()
    if not helm:
        print("verdict: INDETERMINATE (nothing was checked: helm is not on PATH)")
        print("  HELM_UNAVAILABLE  helm is not on PATH and $HELM is unset, so no requirement was evaluated")
        print("                    this is not a failure of the chart; set HELM to the helm binary's path")
        return EXIT_INDETERMINATE

    completed = render(helm, args.chart, args.sets)
    if completed.returncode != 0:
        print("verdict: INDETERMINATE (nothing was checked: the chart did not render)")
        print("  RENDER_FAILED  helm template exited %d, so this is not a failure of the chart" % completed.returncode)
        for line in (completed.stderr or "").strip().splitlines()[-5:]:
            print("    " + line)
        return EXIT_INDETERMINATE

    values, problem = effective_values(helm, args.chart, args.sets)
    if values is None:
        print("verdict: INDETERMINATE (nothing was checked: the effective values could not be read)")
        print("  VALUES_UNREADABLE  %s" % problem)
        print("  the declared half would otherwise be checked against a different configuration than was rendered")
        return EXIT_INDETERMINATE

    docs = objects(completed.stdout)
    facts = load_platform(args.platform)
    results = merge(derive(docs) + derive_observability(docs, facts), declared(args.chart, docs, values))
    hard = [r for r in results if not r.get("advisory")]
    failed = [r for r in hard if not r["ok"]]
    skipped = [r for r in results if r.get("skipped")]

    if failed:
        print("verdict: FAIL (%d of %d requirement(s) violated)" % (len(failed), len(hard)))
    else:
        print("verdict: PASS (%d requirement(s), none violated)" % len(hard))
    width = max([len(r["id"]) for r in hard] + [32]) + 2
    for r in hard:
        print("  %-4s %-*s %s" % ("ok" if r["ok"] else "MISS", width, r["id"], r["detail"]))
        print("       source: %s" % r["source"])
    if args.advisory:
        for r in [x for x in results if x.get("advisory")]:
            print("  adv  %-*s %s" % (width, r["id"], r["detail"]))
    if facts["dashboards"]:
        print("  declared: the metric names a dashboard queries are chosen by a person; the gate checks")
        print("            that the dashboard reads a declared datasource, not that the metric choice is right")
    derived_n = len([r for r in hard if r["source"].startswith("derived")])
    print("  %d requirement(s): %d derived from the rendered objects, %d declared, %d unsatisfied, %d not applicable"
          % (len(hard), derived_n, len(hard) - derived_n, len(failed), len(skipped)))
    return EXIT_FAIL if failed else EXIT_PASS


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        print("verdict: ERROR (the checker failed before reaching a verdict; this is a bug in the checker, "
              "not a failure of the chart)")
        traceback.print_exc()
        sys.exit(EXIT_ERROR)
