# Post-deploy validation

`verifier/verify.py` is the third layer of the gate. `checker/check.py` judges the rendered objects
before a merge: it can prove a metrics port is declared and reachable through a Service, and nothing
about whether anything is ever scraped. This runs after the rollout and asks the running system
whether each thing the chart declared is actually there.

Two rules hold it together:

- **The declaration is data, not evidence.** `values.yaml` says what the app emits. That is the list
  of questions. Every answer comes from an API: the Kubernetes API, the metrics store, the log
  store, the rules API. Nothing here reads a file and calls it proof.
- **An unreadable store is not a pass.** A store that times out, refuses, or answers with an error
  makes its requirements INDETERMINATE, and INDETERMINATE never reads as PASS.

## What it validates, per workload in the chart's `contract` block

Every check is per replica: each pod's own UID or name has to appear in the evidence.

| class | the question it asks the live system | a MISS means |
| --- | --- | --- |
| `vmLogs` | a line from this pod's node, in the log store, since the pod started | nothing ships the node's logs, or the node is not covered |
| `applicationLogs` | the declared `startupLine` in this pod's own stream, since it started | the collector is not reading this container (or file), or the app never writes it |
| `vmMetrics` | node exporter's target for this pod's node is up and has scraped samples | the node has no exporter, or nothing scrapes it |
| `podMetrics` | kube-state-metrics carries a series for this pod's UID | kube-state-metrics is missing or not watching the namespace |
| `applicationMetrics` | a target selects this pod, on the declared port, at the declared path, is up, and the store holds series from the pod | nothing scrapes the endpoint, or it serves a different path |
| `exporters` | the exporter container is in the live pod spec and the declared `successMetric` exists | the sidecar was patched out, or it is not scraped |
| `extraMonitoring` | the declared rule is loaded in the rules API and the declared probe reports success | the rule never reached the collector, or the probe fails |

Two more, per run:

- **`namespace/<pod>/is-accounted-for`** — every pod in the release namespace resolves to a
  workload the chart renders, through the `helm-gate/workload` annotation and an owner reference. A
  pod with no annotation, an annotation no contract entry matches, or no owner is a MISS. This needs
  one release per namespace; where the policy cannot promise that, the requirement is INDETERMINATE
  rather than guessed at.
- **`release/revision-is-synced`** — when `--argocd-app` is given, the Application is Synced,
  Healthy, and at the revision being judged. Without it the requirement is a SKIP, and the report
  says nothing proved the running pods are this revision.

Binding, before any signal is believed: the running pod's containers and images must equal the
render, and the pod must be Ready. With `imageBinding: digest` in the policy, every image must also
be pinned by digest, because a tag can resolve to a different image than the one verified.

## What it fails on, and what it refuses to decide

| verdict | exit | when |
| --- | --- | --- |
| PASS | 0 | every applicable requirement verified against live evidence |
| FAIL | 1 | something declared is absent, not reporting, not the rendered release, or not accounted for |
| INDETERMINATE | 2 | a store was unreadable, a permission was missing, the log retention cannot cover the pod's start, the namespace is shared, no verdict exists for this release, or the verdict expired |
| ERROR | 3 | the verifier was called wrongly, or the contract or policy is malformed |

A SKIP exists only where the policy grants an exemption. A SKIP is printed as `skip` and counted
apart from the verified requirements, because an exemption is not a verification.

## How to run it

```sh
# after the rollout, against the live stores (any Prometheus-compatible and VictoriaLogs endpoint)
python3 verifier/verify.py check \
  --chart . --namespace helm-gate-demo --release helm-gate \
  --revision "$(git rev-parse HEAD)" \
  --argocd-app helm-gate \
  --k8s-api https://127.0.0.1:6443 --k8s-token-file /var/run/token \
  --metrics-url http://victoriametrics.monitoring:8428 \
  --logs-url http://victorialogs.monitoring:9428 \
  --policy policy/policy.yaml --verdict-dir verdicts --ttl 60

# the check a production promotion reads: no cluster access, just the verdict record
python3 verifier/verify.py promotion \
  --namespace helm-gate-demo --release helm-gate --revision "$(git rev-parse HEAD)" \
  --image web=nginx@sha256:... --image datastore=nginx@sha256:... \
  --policy policy/policy.yaml --verdict-dir verdicts

# offline: the same checks against a rendered manifest file and fake stores
python3 -m unittest discover -s tests -p 'test_verifier.py' -v
```

The verifier renders the synced revision itself (`helm template`), so a pod spec is never compared
against a render the chart wrote. `--manifests FILE` skips helm and reads a render that was produced
elsewhere; the tests use it so they need no helm and no cluster.

## What is stubbed, and what is assumed

- **The stores are addressed, not installed.** The verifier speaks the Prometheus query API
  (`/api/v1/query`, `/api/v1/targets`, `/api/v1/rules`) and the VictoriaLogs query API
  (`/select/logsql/query`). No Prometheus, VictoriaMetrics or VictoriaLogs was run in this branch:
  the tests drive fake HTTP stores with the same shapes.
- **Collector adapters are a policy table.** `policy.yaml` says which job name, node label and log
  field a collector uses. A collector with no adapter makes its requirements INDETERMINATE.
- **Per-replica evidence needs two relabels that do not exist yet.** The metrics store must carry
  the pod's UID (or a name that is stable enough) on scrape targets, and the log store must carry
  `pod`/`namespace`/`container` fields. The metrics checks ask for `kube_pod_info{uid=...}` and the
  log checks ask by pod name; both are stated preconditions in the policy, not assumptions the code
  papers over.
- **RBAC is not created here.** The verifier needs `get/list` on pods in the release namespace and
  on the Argo Application, plus read access to both stores. It is meant to run from the platform's
  own Application with its own ServiceAccount, not from the chart being judged.
- **Nothing is applied to a cluster in this branch.** No `kubectl`, no Argo, no work VM. The chart
  gained a `contract` block and one pod annotation per workload so the verifier has an input; the
  PostSync hook in `templates/hook.yaml` is unchanged and still unverified.

## The two open decisions, kept as switches

**1. Where the verdict runs.** `--mode platform` (default) writes a verdict record keyed on the
release (namespace, release, revision, contract hash, policy revision, images) with a TTL, and a
promotion reads it. `--mode hook` runs the same checks in-cluster and exits non-zero so an Argo
PostSync hook fails the sync. The hook is the weaker option: Argo runs it after a successful sync,
so it produces no verdict for a release stuck in CrashLoopBackOff, and a hook runs after the merge,
so it cannot block one. Recommendation: platform mode, with the chart's hook kept only as a
notification trigger.

**2. Where "mandatory" lives.** `--policy-source platform` (default) reads the mandatory classes
and the exemptions from a file the application does not own. `--policy-source app` accepts a policy
inside the chart's own tree and marks the run self-certified; it refuses a policy path outside the
chart, so the switch cannot be used to pretend. The chart can only *ask* for an exemption, with a
reason; the policy grants it, with an owner and an expiry, and an expired or missing grant is a
FAIL. Recommendation: platform policy. A chart that carries its own rules can delete them, which
makes the gate self-certification.

Both switches are one flag each and both paths are tested.
