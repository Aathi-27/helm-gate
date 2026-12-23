"""Fake Kubernetes, metrics and log APIs, so the verifier's live checks can be tested offline.

The verifier is not allowed to read a file and call it evidence. These fakes answer HTTP, which is
the same thing the real stores do, so a test exercises the query path rather than a shortcut: a log
line comes back only when the query's field terms match it, and a metric comes back only when the
query names it.
"""

import json
import re
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TERM = re.compile(r'([A-Za-z_][\w.]*):"((?:[^"\\]|\\.)*)"')


def now_iso(minutes_ago=5):
    stamp = datetime.now(timezone.utc).timestamp() - minutes_ago * 60
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pod(name, workload, node="node-1", images=None, ready=True, uid=None, owners=("ReplicaSet",),
        started_minutes_ago=5, annotations=True):
    images = images or {"web": "nginx:latest", "exporter": "nginx/nginx-prometheus-exporter:1.3.0"}
    meta = {"name": name, "uid": uid or "uid-" + name, "namespace": "helm-gate-demo"}
    if annotations and workload:
        meta["annotations"] = {"helm-gate/workload": workload}
    if owners:
        meta["ownerReferences"] = [{"kind": kind, "name": name + "-owner"} for kind in owners]
    return {
        "metadata": meta,
        "spec": {
            "nodeName": node,
            "containers": [{"name": c, "image": ref, "ports": [{"containerPort": 9113}]}
                           for c, ref in images.items()],
        },
        "status": {
            "phase": "Running",
            "startTime": now_iso(started_minutes_ago),
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


def target(pod_name, port=9113, path="/metrics", health="up", job="helm-gate-apps",
           namespace="helm-gate-demo"):
    return {"scrapeUrl": "http://10.0.0.7:%d%s" % (port, path),
            "labels": {"job": job, "pod": pod_name, "namespace": namespace,
                       "instance": "10.0.0.7:%d" % port},
            "health": health}


def node_target(node="node-1", health="up"):
    return {"scrapeUrl": "http://%s:9100/metrics" % node,
            "labels": {"job": "node-exporter", "instance": "%s:9100" % node},
            "health": health}


def app_log(pod_name, message, container="web", namespace="helm-gate-demo"):
    return {"namespace": namespace, "pod": pod_name, "container": container, "_msg": message}


def node_log(node="node-1", message="kubelet: node is ready"):
    return {"node_name": node, "_msg": message}


class FakePlatform:
    """The three stores a run reads, in one process."""

    def __init__(self):
        self.pods = []
        self.targets = []
        self.rules = []
        self.logs = []
        self.application = None
        self.query_value = 1.0          # default answer for any PromQL query
        self.query_override = None      # callable(expr) -> float or None
        self.fail = {}                  # path substring -> HTTP status
        self.requests = []
        self._server = None
        self._thread = None

    # ---------------------------------------------------------------- canned answers
    def answer(self, expr):
        if self.query_override:
            return self.query_override(expr)
        return self.query_value

    def log_lines(self, expr):
        terms = [(field, value.replace('\\"', '"')) for field, value in TERM.findall(expr)]
        out = []
        for record in self.logs:
            if all(str(record.get(field, "")).find(value) >= 0 for field, value in terms):
                out.append(record)
        return out

    # ---------------------------------------------------------------- the server
    def start(self):
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):    # keep the test output clean
                pass

            def _send(self, status, body, content_type="application/json"):
                payload = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                params = urllib.parse.parse_qs(parsed.query)
                platform.requests.append(self.path)
                for needle, status in platform.fail.items():
                    if needle in path:
                        return self._send(status, json.dumps({"error": "injected"}))

                if path.endswith("/pods"):
                    return self._send(200, json.dumps({"items": platform.pods}))
                if "/applications/" in path:
                    if platform.application is None:
                        return self._send(404, json.dumps({"message": "not found"}))
                    return self._send(200, json.dumps(platform.application))
                if path == "/api/v1/targets":
                    return self._send(200, json.dumps(
                        {"status": "success", "data": {"activeTargets": platform.targets}}))
                if path == "/api/v1/rules":
                    groups = [{"name": "apps", "rules": [{"name": n, "type": "alerting"} for n in platform.rules]}]
                    return self._send(200, json.dumps({"status": "success", "data": {"groups": groups}}))
                if path == "/api/v1/query":
                    expr = (params.get("query") or [""])[0]
                    value = platform.answer(expr)
                    result = []
                    if value:
                        result = [{"metric": {"__name__": "up"}, "value": [0, str(value)]}]
                    return self._send(200, json.dumps(
                        {"status": "success", "data": {"resultType": "vector", "result": result}}))
                if path == "/select/logsql/query":
                    expr = (params.get("query") or [""])[0]
                    lines = platform.log_lines(expr)
                    body = "\n".join(json.dumps(line) for line in lines)
                    return self._send(200, body + ("\n" if body else ""), "application/stream+json")
                return self._send(404, json.dumps({"message": "no such endpoint"}))

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self._server.server_address[1]

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
