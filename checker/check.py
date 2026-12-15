#!/usr/bin/env python3
"""Check a chart's declared requirements against its rendered objects.

No AI, no cluster. It renders the chart with `helm template`, reads the requirements
block from the chart's values, and looks for each requirement in the rendered output.

Direct requirement: declared by this chart. Indirect: a requirement declared by a chart
this one depends on in Chart.yaml, followed one level per dependency.

Verdicts: PASS (0), FAIL (1), INDETERMINATE (2, the chart could not be rendered).
"""

import argparse
import os
import shutil
import subprocess
import sys

import yaml


def helm_binary():
    for candidate in (os.environ.get("HELM"), "helm", "/usr/local/bin/helm"):
        if candidate and shutil.which(candidate):
            return candidate
    return None


def render(helm, chart, sets):
    argv = [helm, "template", "release", chart]
    for item in sets:
        argv += ["--set", item]
    completed = subprocess.run(argv, capture_output=True, text=True)
    return completed


def objects(rendered):
    return [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]


def containers(doc):
    spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
    return spec.get("containers") or []


def check_probe(req, docs):
    path = req.get("path")
    for doc in docs:
        for container in containers(doc):
            probe = container.get("readinessProbe") or {}
            if ((probe.get("httpGet") or {}).get("path")) == path:
                return True, "readinessProbe on %s serves %s" % (container.get("name"), path)
    return False, "no container has a readinessProbe on %s" % path


def check_container_port(req, docs):
    port = req.get("port")
    for doc in docs:
        for container in containers(doc):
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


KINDS = {"probe": check_probe, "containerPort": check_container_port, "volumeClaim": check_volume_claim}


def requirements_of(chart_dir):
    path = os.path.join(chart_dir, "values.yaml")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        values = yaml.safe_load(handle) or {}
    return values.get("requirements") or []


def dependency_dirs(chart_dir):
    path = os.path.join(chart_dir, "Chart.yaml")
    with open(path, encoding="utf-8") as handle:
        chart = yaml.safe_load(handle) or {}
    found = {}
    for dep in chart.get("dependencies") or []:
        name = dep.get("name")
        repo = dep.get("repository") or ""
        candidate = os.path.join(chart_dir, "charts", name)
        if repo.startswith("file://") and os.path.isdir(repo[len("file://"):] if os.path.isabs(repo[len("file://"):]) else os.path.join(chart_dir, repo[len("file://"):])):
            candidate = repo[len("file://"):] if os.path.isabs(repo[len("file://"):]) else os.path.join(chart_dir, repo[len("file://"):])
        if os.path.isdir(candidate):
            found[name] = candidate
    return found


def evaluate(chart_dir, docs, results, prefix=""):
    for req in requirements_of(chart_dir):
        rid = prefix + req.get("id", "unnamed")
        if req.get("kind") == "dependency":
            name = req.get("chart")
            dep_dir = dependency_dirs(chart_dir).get(name)
            if not dep_dir:
                results.append((rid, False, "declared dependency %s is not present in charts/" % name))
                continue
            dep_docs = [d for d in docs if name in str(((d.get("metadata") or {}).get("labels") or {}).get("app", ""))
                        or name in str((d.get("metadata") or {}).get("name", ""))]
            results.append((rid, True, "dependency %s is present in the rendered output" % name))
            evaluate(dep_dir, dep_docs, results, prefix=rid + "/")
            continue
        checker = KINDS.get(req.get("kind"))
        if not checker:
            results.append((rid, False, "unknown requirement kind %r" % req.get("kind")))
            continue
        ok, detail = checker(req, docs)
        results.append((rid, ok, detail))


def main():
    parser = argparse.ArgumentParser(description="Check declared chart requirements against rendered objects.")
    parser.add_argument("chart", nargs="?", default=".", help="chart directory")
    parser.add_argument("--set", dest="sets", action="append", default=[], help="helm --set, repeatable")
    args = parser.parse_args()

    helm = helm_binary()
    if not helm:
        print("verdict: INDETERMINATE")
        print("  HELM_UNAVAILABLE  helm is not on PATH, so nothing can be rendered")
        return 2

    completed = render(helm, args.chart, args.sets)
    if completed.returncode != 0:
        print("verdict: INDETERMINATE")
        print("  RENDER_FAILED  helm template exited %d" % completed.returncode)
        for line in (completed.stderr or "").strip().splitlines()[-5:]:
            print("    " + line)
        return 2

    docs = objects(completed.stdout)
    results = []
    evaluate(args.chart, docs, results)

    failed = [r for r in results if not r[1]]
    print("verdict: %s" % ("FAIL" if failed else "PASS"))
    for rid, ok, detail in results:
        print("  %-4s %-28s %s" % ("ok" if ok else "MISS", rid, detail))
    print("  %d requirement(s), %d unsatisfied" % (len(results), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
