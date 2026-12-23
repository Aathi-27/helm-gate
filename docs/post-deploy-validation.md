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
| `vmMetrics` | node exporter's target for this pod's node is up, the node label matches exactly, and the store holds scraped samples for that target | the node has no exporter, nothing scrapes it, or only the target's own `up` series exists |
| `podMetrics` | kube-state-metrics carries a series for this pod's UID | kube-state-metrics is missing or not watching the namespace |
| `applicationMetrics` | a target selects this pod, on the declared port, at the declared path, is up, has `scrape_samples_scraped > 0`, and the store holds series carrying the pod's UID | nothing scrapes the endpoint, it serves a different path, it scrapes nothing, or the series cannot be tied to this replica |
| `exporters` | the exporter container is in the live pod spec, and the declared `successMetric` reports **1** for this pod's namespace and UID | the sidecar was patched out, is not scraped, or the exporter reports itself down |
| `extraMonitoring` | the declared rule is loaded in the rules API and the declared probe reports success | the rule never reached the collector, or the probe fails |

Two more, per workload and per run:

- **`pods/<workload>/replica-count`** — the number of Ready pods is at least the replicas the render
  declares. One Ready pod does not verify a workload that declares three.
- **`namespace/<pod>/is-accounted-for`** — the pod's owner chain has to resolve to a controller this
  release renders (a Deployment's pods resolve through their ReplicaSet), and the pod's
  `helm-gate/workload` annotation has to agree with it. A pod of a rendered controller with no
  annotation, or with the wrong one, is a MISS. A pod that resolves to nothing is INDETERMINATE: it
  may belong to another release sharing the namespace, so the policy's one-release-per-namespace
  promise is what failed, not this app.
- **`release/revision-is-synced`** — when `--argocd-app` is given, the Application is Synced,
  Healthy, and at the revision being judged. Without it the requirement is a SKIP, and the report
  says nothing proved the running pods are this revision.

Binding, before any signal is believed: the pod must be Ready, its containers and images must equal
the render, and it must carry the two annotations its chart stamps on the pod template:

| annotation | what it is | why |
| --- | --- | --- |
| `helm-gate/contract-hash` | sha256 of the contract block of the chart that renders the workload | proves the pod was rendered from this contract, not an older one |
| `helm-gate/config-checksum` | sha256 of that chart's values, minus the contract | proves the pod was rendered from this configuration |

The verifier recomputes both from the values it loads, in the same canonical form the template
reaches with `toJson | sha256sum`: sorted keys, no spaces, Go's HTML escaping. A missing stamp or a
stamp that does not match is INDETERMINATE, because the pod is not provably the release that was
verified; it is not a verdict on the app. Each chart owns its workloads' contract, so the datastore
subchart carries its own block and stamps the hash of that block.

With `imageBinding: digest` in the policy, every image must also be pinned by digest, because a tag
can resolve to a different image than the one verified.

## What it fails on, and what it refuses to decide

| verdict | exit | when |
| --- | --- | --- |
| PASS | 0 | every applicable requirement verified against live evidence |
| FAIL | 1 | something declared is absent, not reporting, not the rendered release, or not accounted for |
| INDETERMINATE | 2 | a store was unreadable, a permission was missing, the log retention cannot cover the pod's start, the namespace is shared, no verdict exists for this release, or the verdict expired |
| ERROR | 3 | the verifier was called wrongly, or the contract or policy is malformed |

A SKIP exists only where the policy grants an exemption. A SKIP is printed as `skip` and counted
apart from the verified requirements, because an exemption is not a verification. A requirement that
was never evaluated, such as the release check when no `--argocd-app` is named, is counted
separately as `not checked`, so it cannot be read as an exemption either. Rows the policy does not
require are printed as `n/r` and left out of every count.

Which classes are mandatory is the policy's decision, not the chart's: `policy.mandatory` lists the
classes a workload must declare, and a class the policy leaves out costs nothing when it is absent.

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

The verifier renders the synced revision itself (`helm template`), with the same `--values` files it
read the contract from, so a pod spec is never compared against a render the chart wrote and the
render never comes from a different set of values than the verdict. `--manifests FILE` skips helm and reads a render that was produced
elsewhere; the tests use it so they need no helm and no cluster.

## What is stubbed, and what is assumed

- **The stores are addressed, not installed.** The verifier speaks the Prometheus query API
  (`/api/v1/query`, `/api/v1/targets`, `/api/v1/rules`) and the VictoriaLogs query API
  (`/select/logsql/query`). No Prometheus, VictoriaMetrics or VictoriaLogs was run in this branch:
  the tests drive fake HTTP stores with the same shapes.
- **Collector adapters are a policy table.** `policy.yaml` says which job name, node label and log
  field a collector uses. A collector with no adapter makes its requirements INDETERMINATE.
- **Per-replica evidence needs two fields the stores must carry.** The metrics store must carry the
  pod's UID as a `uid` label on scrape targets and on the series it scrapes; `monitoring/prometheus.yaml`
  gained that relabel (`__meta_kubernetes_pod_uid` to `uid`). The log store must carry `pod`,
  `namespace`, `container` and `pod_uid` fields; the log checks ask by all four. A target without the
  UID label makes its metrics requirement INDETERMINATE rather than satisfied by a name.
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

**1b. Whether an image is bound by tag or by digest.** `policy.yaml` sets `imageBinding: tag` so the
demo can run before its chart pins digests; the contract decided digest, and flipping that one line
is the change. In digest mode a tag-only image is a FAIL, because the running pod cannot be bound to
the verified image. The verdict record is keyed on digests either way, and a promotion that names a
tag instead of a digest is INDETERMINATE.

**2. Where "mandatory" lives.** `--policy-source platform` (default) reads the mandatory classes
and the exemptions from a file the application does not own. `--policy-source app` accepts a policy
inside the chart's own tree and marks the run self-certified; it refuses a policy path outside the
chart, so the switch cannot be used to pretend. The chart can only *ask* for an exemption, with a
reason; the policy grants it, with an owner and an expiry, and an expired or missing grant is a
FAIL. Recommendation: platform policy. A chart that carries its own rules can delete them, which
makes the gate self-certification. A self-certified verdict now says so in its record and in its
JSON, and a promotion reading one prints the warning, so it cannot be mistaken for a platform
verdict. Whether `--policy-source app` should be allowed to exist at all is a decision for the
platform owner, not something this branch settles.

Both switches are one flag each and both paths are tested.
