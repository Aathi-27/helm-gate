# helm-gate

One chart, one `values.yaml`, two ways to deploy it (plain Helm, or Argo CD from Git), and a gate
that refuses the chart when the objects it renders do not satisfy the requirements the chart declares.

## What is in here

| file | what it is |
| --- | --- |
| `Chart.yaml` | the app, and its one dependency (`charts/datastore`) |
| `values.yaml` | every value that can vary: image, ports, probe path, replicas, datastore, requirements |
| `templates/app.yaml` | Deployment + Service, every field from values |
| `charts/datastore/` | the dependency's own chart, with its own declared requirement |
| `checker/check.py` | the gate: renders the chart, reads the declared requirements, checks the rendered objects |
| `argocd/application.yaml` | the Argo CD Application: same repo, same chart, same values |
| `examples/worker/` | a second, unrelated chart, to show the checker needs no change per app |

Nothing in `templates/` contains a port, a path, an image or a size. Nothing in `checker/check.py`
contains a product name, a port, a path, a service name or a dependency name. The requirements block
is the only place an application states what it needs, and `*Ref` entries point at other values so a
port or a path is written once:

```yaml
app:
  ports: {http: 8080, metrics: 9090}
  probePath: /healthz
  metrics: {enabled: true, path: /metrics}

requirements:
  - {id: health-endpoint,  kind: probe,         pathRef: app.probePath}
  - {id: metrics-endpoint, kind: containerPort, portRef: app.ports.metrics, when: app.metrics.enabled}
  - {id: datastore,        kind: dependency,    chart: datastore}
```

`when:` makes a requirement apply only while that value is true, so turning metrics off removes both
the port and the requirement that asks for it.

## Path A: plain Helm

```sh
helm template helm-gate . | less        # render first, to see exactly what would be applied
helm upgrade --install helm-gate . -n helm-gate-demo --create-namespace
kubectl -n helm-gate-demo get pods      # expect 2 pods Running, 2/2 Ready
```

## Path B: Argo CD, same chart, same values

```sh
kubectl apply -f argocd/application.yaml
kubectl -n argocd get application helm-gate
# then Sync once, in the UI: kubectl -n argocd port-forward svc/argocd-server 8080:80
kubectl -n helm-gate-demo get pods
```

The Application points at `main`, path `.`, and passes no values of its own, so Argo CD renders
exactly the chart and `values.yaml` that Path A used. There is no second copy of the manifests.

## The gate

```sh
python3 checker/check.py .                                # PASS, exit 0
python3 checker/check.py . --set app.metrics.enabled=false # FAIL, exit 1, "no container exposes port 9090"
python3 checker/check.py examples/worker                   # PASS, a different app, zero code change
```

```
$ python3 checker/check.py .
verdict: PASS
  ok   health-endpoint              readinessProbe on web serves /healthz
  ok   metrics-endpoint             container web exposes 9090
  ok   datastore                    dependency datastore is present in the rendered output
  ok   datastore/datastore-data-volume container datastore mounts data at /data
  4 requirement(s), 0 unsatisfied
```

Exit codes: 0 PASS, 1 FAIL, 2 INDETERMINATE (the chart could not be rendered, or helm is missing).
Supported kinds today: `probe`, `containerPort`, `volumeClaim`, `volumeMount`, `dependency`. An
unknown kind is reported, never silently passed.

## Verified and not verified

Verified here, on a fresh clone of this repo, with Helm 3.16.3: the chart renders, both paths read the
same values, the gate passes on the chart, fails when a declared requirement stops being met, and
passes on a second unrelated chart with no code change.

Not verified, because there is no cluster here: no `helm install` has been run, no Argo CD sync has
been performed, no pod has been seen Running. The two command blocks above are the steps, not a
record of having done them. `templates/hook.yaml` (an Argo CD PostSync Job that would run the gate)
is off by default and unverified.
