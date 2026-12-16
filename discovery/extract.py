"""Deterministic extraction. This is the path that runs with no model and no key."""

import os
import re

from .sources import citation, iter_files, read_lines


def candidates_from_templates(repo):
    out = []
    for path in iter_files(repo, ("templates", "charts")):
        lines = read_lines(path)
        for number, line in enumerate(lines, start=1):
            match = re.search(r"path:\s*(\S+)", line)
            if match and any("Probe" in l for l in lines[max(0, number - 6):number]):
                token = match.group(1)
                out.append({
                    "id": "probe-path-%s" % token.strip("/").replace("/", "-"),
                    "subject": token,
                    "expectation": "the container serves %s on the port its probe names" % token,
                    "artifact": {"path": path, "line": number},
                    "token": token,
                    "machine_checkable": True,
                    "origin": "derived",
                    "templated": "{{" in token,
                })
            port = re.search(r"containerPort:\s*(\d+)", line)
            if port:
                token = port.group(1)
                out.append({
                    "id": "container-port-%s" % token,
                    "subject": "port %s" % token,
                    "expectation": "port %s is reachable through a Service" % token,
                    "artifact": {"path": path, "line": number},
                    "token": token,
                    "machine_checkable": True,
                    "origin": "derived",
                })
    return out


def candidates_from_docs(repo):
    out = []
    for path in iter_files(repo, (".github", "checker", "argocd")):
        lines = read_lines(path)
        for number, line in enumerate(lines, start=1):
            if "checker/check.py" in line:
                out.append({
                    "id": "gate-must-pass",
                    "subject": "the gate",
                    "expectation": "the chart's requirements hold when the gate runs",
                    "artifact": {"path": path, "line": number},
                    "token": "checker/check.py",
                    "machine_checkable": True,
                    "origin": "declared",
                })
    readme = os.path.join(repo, "README.md")
    if os.path.exists(readme):
        for number, line in enumerate(read_lines(readme), start=1):
            if "requirement" in line.lower() and "declared" in line.lower():
                out.append({
                    "id": "readme-declares-requirements",
                    "subject": "README",
                    "expectation": "the README states which requirements are declared rather than derived",
                    "artifact": {"path": "README.md", "line": number},
                    "token": "declared",
                    "machine_checkable": False,
                    "origin": "ambiguous",
                })
    return out



def resolve(repo, candidate):
    """Attach a citation, or return None if the candidate cannot cite a real line."""
    artifact = candidate.get("artifact") or {}
    found = citation(repo, artifact.get("path", ""), artifact.get("line", 0), candidate.get("token"))
    if not found:
        return None
    candidate = dict(candidate)
    candidate["artifact"] = found
    candidate.pop("token", None)
    return candidate


def deterministic(repo):
    return candidates_from_templates(repo) + candidates_from_docs(repo)
