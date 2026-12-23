# The production stage of the gate

The gate has three stages, one per place the release can be stopped:

| stage | what it asks | where it lives |
| --- | --- | --- |
| PR | does the rendered chart declare everything it needs | `checker/check.py` |
| QA | is every declared signal actually there after Argo syncs | `verifier/verify.py` |
| production | is the promoted release serving, production-shaped, and wired to the dependencies it declares | `verifier/production.py` |

`verifier/production.py` imports `verifier/verify.py` rather than reimplementing it: the same
`Sources` (Kubernetes, metrics, logs), the same `result`/`miss`/`unknown` rows, the same
`summarise()` that turns rows into one of the four verdicts, the same policy file, the same verdict
record (stamped `"stage": "production"`), and the same exit codes `0 PASS / 1 FAIL / 2 INDETERMINATE
/ 3 ERROR`.

Two rules carry over unchanged: the declaration is data and never evidence, so every answer comes
from an API; and a check that could not run is INDETERMINATE, never PASS. A production run that
cannot read the pod list stops before judging anything.

```sh
python3 verifier/production.py \
  --chart . --namespace helm-gate-prod --release helm-gate --revision "$(git rev-parse HEAD)" \
  --argocd-app helm-gate --k8s-api https://127.0.0.1:6443 --k8s-token-file /var/run/token \
  --metrics-url http://victoriametrics.monitoring:8428 --policy policy/policy.yaml
```

## 1. Health

The release is actually serving after promotion.

| requirement | the question | a MISS means |
| --- | --- | --- |
| `health/<workload>/is-running` | a pod in this namespace carries the workload's annotation | the workload is not deployed |
| `health/pods/<workload>/replica-count` | as many Ready pods as the render declares | a replica never came up |
| `health/pods/<workload>/<pod>/is-ready` | the pod's Ready condition | the pod is running but not serving |
| `health/binding/...` | the pod is the release that was rendered (images, contract stamp, config stamp) | the pod is not provably this release |
| `health/service/<service>/has-ready-endpoints` | the Service's Endpoints object holds a ready address | nothing behind the Service is serving, or the Service is not in the namespace |
| `health/<workload>/health-signal-is-fresh` | the app's own health signal exists and is current | see below |

The health signal is taken from the contract where the contract declares one: an
`extraMonitoring` entry with a `probeJob`, read from the metrics store as
`<probeMetric>{job="<probeJob>"}`, and the newest sample has to be inside the freshness window
(`policy.healthFreshnessSeconds`, default 300 s). A sample that exists but is an hour old is a MISS:
it says the probe reported once, not that the app is healthy now.

Where the contract declares no probe, the containers' own readiness probes are the signal the
kubelet re-evaluates continuously, so every container must declare a readiness probe and every pod
must be Ready. If neither exists the requirement is a MISS, not a skip: production health is then
unconfigured, and an unconfigured check must not read as a passed one.

A 404 on the Endpoints object is a MISS (the Service the chart renders is not in the namespace);
every other read error is INDETERMINATE.

## 2. Anti-pattern review

**This rule set is a first pass.** The shapes below are ones that make a release fragile; which of
them a release may ship with is the platform owner's decision, not this branch's. Raju settles the
final list.

| rule | the shape it rejects |
| --- | --- |
| `single-replica` | a Deployment or StatefulSet with fewer than 2 replicas (a DaemonSet is exempt: its replica count is the node count) |
| `no-resource-limits` | a container without a `cpu` or `memory` limit |
| `floating-tag` | an image that is `latest`, untagged, or pinned by tag alone (a digest is accepted) |
| `no-readiness-probe` | a container without a readiness probe |
| `service-selects-nothing` | a Service whose selector matches no pod template this chart renders |

Each rule is checked twice: against the rendered object and against the live pod spec, because the
render is a promise and the pod spec is what runs. Each rule fails the run by default. `policy.yaml`
can downgrade a named rule to `advisory`, which keeps it visible as `n/r` and stops it blocking; a
rule name that does not exist, or a severity that is not `fail` or `advisory`, is an ERROR, so a typo
cannot quietly switch a check off. A live pod spec that cannot be read makes that workload's live
rows INDETERMINATE rather than passing shapes nobody saw.

The demo chart in this repository will fail `single-replica`, `no-resource-limits` and
`floating-tag` in production. That is a true statement about the demo, not a bug in the rules: it
runs one replica per workload, declares no limits, and tags its images `latest`.

## 3. Cross-dependency correlation, the narrow version

**What it checks.** Every dependency the chart declares has to be a live object in this release. A
dependency is read from both places the chart states one: `Chart.yaml`'s `dependencies` list (with
its `condition`) and a `values.yaml` requirement of `kind: dependency`. The rendered objects a
dependency owns are found with the same heuristic `checker/check.py` uses (`rendered_by`), so the PR
stage and the production stage mean the same thing by "this object came from that dependency".

For each declared dependency:

- it renders nothing, and its condition is true (or absent) → **INDETERMINATE**. The chart says it
  needs this and nothing in the release came from it, so the dependency resolves to nothing. It is
  not a PASS and not a verdict on the app.
- it renders a workload, and live pods carry that workload's annotation in this release's namespace
  → PASS.
- it renders only a Service, and that Service's Endpoints object exists in the namespace → PASS.
- it renders something, but no live workload carries it and no Service of it is in the namespace →
  **INDETERMINATE**.
- its condition is false in the effective values → not applicable, printed as `n/r`. A dependency the
  chart switched off is not a dependency that failed.

**What it deliberately does not claim.** It does not prove the application uses the dependency, that
the declared dependency is the right one, that the dependency is healthy in its own right, or that a
dependency's own dependencies are live. It is one direction only: declared → present.

**The open question, for Raju and Vikash.** What else should cross-dependency correlation cover?
Specifically: (a) should it prove the application actually uses the dependency (for example that a
configured endpoint, environment variable or volume points at it), and if so from what evidence; (b)
should a dependency's own dependencies be followed transitively, and where does that stop; (c)
should the correlation carry a health or version condition (the dependency is live *and* serving *and*
the version the chart asked for); and (d) does "the same release" mean the same namespace, the same
Argo Application, or the same Helm release name, since those can differ. This branch answers none of
those; it answers only "declared and present in this release".

## What was not built, and what is assumed

- **Nothing was applied anywhere.** No cluster, no work VM, no `kubectl`, no Argo. The stage was
  exercised against fake HTTP stores in `tests/test_production.py`; the QA verifier's own fake
  Kubernetes gained an Endpoints endpoint and a sample timestamp so the health checks could be
  driven offline.
- **No production Application is created.** The chart still ships one Argo Application
  (`argocd/application.yaml`, QA). A production Application, its namespace and its RBAC are the
  platform's to create; this stage reads them by `--namespace`, `--release` and `--argocd-app`.
- **The verdict record is written under `verdicts/production` by default**, so a production record
  cannot overwrite the QA record a promotion reads. `verify.py promotion` is unchanged and still
  reads the QA record; a production promotion gate would read the production one the same way.
- **No alerting on the production verdict.** A failed production verdict is a record and an exit
  code; who gets told is a platform decision.
