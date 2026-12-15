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

## Run it on the cluster

Three commands, in this order:

```sh
kubectl apply -f argocd/application.yaml
kubectl -n argocd get application helm-gate
python3 checker/check.py .
```

1. registers the Application with Argo CD. Sync is manual on purpose, so nothing reaches the cluster
   until you click Sync in the Argo CD UI (`kubectl -n argocd port-forward svc/argocd-server 8080:80`).
2. shows its sync and health state: SYNC STATUS and HEALTH STATUS are the two columns that matter.
3. runs the checker locally against the chart, which needs no cluster.

Two things about the cluster configuration, stated rather than hidden:

- **Images.** Both images are `nginx:latest` and `busybox:1.36`, with `imagePullPolicy: IfNotPresent`, so a
  node that already has them does not pull. If `nginx:latest` is not the name of the local image, point the
  chart at the local one: `--set image.repository=<local image name> --set image.tag=<tag>`.
- **Storage.** The chart's default asks for a `PersistentVolumeClaim`. A bare kubeadm cluster often has no
  StorageClass, so the claim would sit Pending and the app would never go healthy. The Application therefore
  sets `datastore.persistence.enabled=false`, which renders the datastore with `emptyDir` instead. That means
  the declared PVC requirement is genuinely not satisfied in the cluster configuration, and the checker says
  so: run `python3 checker/check.py . --set datastore.persistence.enabled=false` and the datastore requirement
  reports MISS. The PASS run above uses the chart defaults, where the claim is rendered.

## Nothing in the checker knows this app

The checker has no product name, no port number, no path, no service name and no dependency name in
its code. It reads every requirement from the chart's own `requirements` block and follows dependencies
from `Chart.yaml`. To show that, `examples/worker/` is a second, unrelated chart: different ids, a
different probe path, a different port, a different claim, and no dependency at all.

```
$ python3 checker/check.py examples/worker
verdict: PASS
  ok   ready-endpoint               readinessProbe on worker serves /ready
  ok   admin-port                   container worker exposes 8081
  ok   cache-volume                 PersistentVolumeClaim cache is rendered
  3 requirement(s), 0 unsatisfied

$ python3 checker/check.py examples/worker --set adminPort=9999
verdict: FAIL
  ok   ready-endpoint               readinessProbe on worker serves /ready
  MISS admin-port                   no container exposes port 8081
  ok   cache-volume                 PersistentVolumeClaim cache is rendered
  3 requirement(s), 1 unsatisfied
```

What the checker supports today is a fixed vocabulary of check kinds: `probe`, `containerPort`,
`volumeClaim`, and `dependency`. A requirement of another kind is reported as an unknown kind rather
than silently passing, and adding a kind is a small, generic addition to the checker, not a per-app one.

## The Argo CD PostSync hook

`templates/hook.yaml` is a Job annotated `argocd.argoproj.io/hook: PostSync`, so it runs after Argo CD
syncs and a failure fails the sync. It is off by default (`hook.enabled=false`) and **it is not verified**:
there was no cluster available to run it on, and it needs the cluster to reach github.com and to install
helm and python at run time. It is the next step, not a working path.
