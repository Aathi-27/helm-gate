# helm-gate

A small proof that a Helm chart can declare what an application needs, and that a checker can
refuse the chart when the rendered objects do not provide it. No AI, no cluster.

The chart is a toy web app. Its `values.yaml` carries a `requirements` block:

```yaml
requirements:
  - id: health-endpoint
    kind: probe
    path: /healthz
  - id: metrics-endpoint
    kind: containerPort
    port: 9090
  - id: datastore
    kind: dependency
    chart: datastore
```

`charts/datastore` is a real dependency of the chart (`Chart.yaml` -> `dependencies`), and it declares
its own requirement, a `PersistentVolumeClaim` named `data`. That is the difference the checker keeps:

- **direct** requirement: declared by this chart, checked against this chart's rendered objects
- **indirect** requirement: declared by a chart this one depends on, followed through `Chart.yaml`,
  checked against that dependency's rendered objects

## Run it

```sh
helm template release . > /dev/null   # the chart renders
python3 checker/check.py .            # PASS
python3 checker/check.py . --set metrics.enabled=false   # FAIL
```

Requires `helm` on PATH (tested with Helm 3.16.3) and PyYAML.

## Passing run

```
$ python3 checker/check.py .
verdict: PASS
  ok   health-endpoint              readinessProbe on web serves /healthz
  ok   metrics-endpoint             container web exposes 9090
  ok   datastore                    dependency datastore is present in the rendered output
  ok   datastore/datastore-data-volume PersistentVolumeClaim data is rendered
  4 requirement(s), 0 unsatisfied
```

## Failing run (the metrics requirement removed)

```
$ python3 checker/check.py . --set metrics.enabled=false
verdict: FAIL
  ok   health-endpoint              readinessProbe on web serves /healthz
  MISS metrics-endpoint             no container exposes port 9090
  ok   datastore                    dependency datastore is present in the rendered output
  ok   datastore/datastore-data-volume PersistentVolumeClaim data is rendered
  4 requirement(s), 1 unsatisfied
```

Exit codes: 0 PASS, 1 FAIL, 2 INDETERMINATE (the chart could not be rendered, or helm is missing).

## What is real, and what is not

Real, and run here: the chart renders, the requirements are read from the chart, the direct
requirement and the indirect one are both checked against the rendered objects, and a missing
requirement produces FAIL with a reason.

Not done, and not claimed:

- **No live cluster check.** The checker reads rendered YAML only. It cannot tell whether the
  datastore actually starts, or whether the metrics port answers. That is a different check against
  a running environment.
- **No Argo CD.** The mentor's flow is deploy to QA through GitOps, check the mandatory set, and only
  then allow the merge. On the machine this was built on, every Argo CD pod is in ImagePullBackOff, so
  nothing could be synced. The next step is the same checker as an Argo CD `PostSync` hook job, so a
  failing check fails the sync.
- **Nothing is enforced yet.** This repo has no CI and no branch protection. It shows the check, not
  the refusal. The refusal half is built and proven separately, on the shop repo.
- **The requirements are still written by hand.** This repo moves where they are declared (into the
  chart, next to the app) and makes them checkable. Deriving them from the application is the next
  problem, not something this does.
