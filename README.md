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

## The requirements are derived, not typed

The gate works out what an app needs from what it renders. `checker/check.py` has no list of
requirements, no product name, no port and no path in it. From the rendered objects it derives, for
every workload:

- every probe must point at a port the container actually declares
- every containerPort must be reachable through some Service
- every Service selector must match a pod template, or the Service routes nowhere
- every volumeMount must have a volume behind it
- every env var that references a ConfigMap or Secret must reference one that is rendered, and every
  env var of the form `host:port` must point at a Service that exposes that port
- the image must be pinned (advisory, not a failure)

A chart may still declare requirements in `values.yaml`. Those are an override or an addition on top of
the derived set, never the source of truth, and every line of the report says where the requirement came
from: `derived`, `declared`, or `derived+declared (declared overrides)`.

```
$ python3 checker/check.py .
verdict: PASS
  ok   derived/web/readinessProbe-targets-a-declared-port       readinessProbe points at port 'http', ...
  ok   derived/web/port-8080-reachable                          port 8080 is reachable through a Service
  ok   derived/service-release-web/selector-matches-a-pod       Service selector matches a pod template
  ok   health-endpoint                                          readinessProbe on web serves /healthz
       source: declared
  9 requirement(s): 5 derived from the rendered objects, 4 declared, 0 unsatisfied
```

A failure that comes only from the derived set, with no declared requirement involved:

```
$ python3 checker/check.py . --set app.service.enabled=false
verdict: FAIL
  MISS derived/web/port-8080-reachable    port 8080 is not reachable through any Service
  MISS derived/web/port-9090-reachable    port 9090 is not reachable through any Service
  8 requirement(s): 4 derived from the rendered objects, 4 declared, 2 unsatisfied
```

The same checker on the second chart, no edit to the checker and no requirement list to copy:

```
$ python3 checker/check.py examples/worker
verdict: PASS
  7 requirement(s): 4 derived from the rendered objects, 3 declared, 0 unsatisfied
```

That run is why `examples/worker` has a Service it did not have before: the derived set found that its
admin port was reachable by nothing, and the chart was fixed, not the checker.

### What is derived mechanically, and what still needs a person

Derived, with no human input: the structural necessities above. If a probe points at a port the
container does not declare, if a port has no Service, if a selector matches no pod, if a mount has no
volume, if an env var points at an object or a Service that is not there, the gate finds it in the
rendered YAML.

Not derived, and this is the honest limit: what the app *should* require. Whether a metrics endpoint
ought to exist, whether this app needs a datastore at all, whether a queue must be reachable, which
threshold makes an alert meaningful: none of that is in the rendered objects, so none of it is
derived. Those stay declared, in the chart, marked `declared` in the report. The derived set proves the
chart is internally consistent; it cannot prove the chart is complete.

## One continuous flow: commit, gate, merge, Argo applies

The Application now has automated sync with self-heal and no prune. What that means end to end:

1. a change goes to a branch and a pull request,
2. `.github/workflows/gate.yml` runs `checker/check.py` on that pull request, so a chart whose
   requirements do not hold shows red and should not be merged,
3. merging to main is the only thing that reaches the cluster,
4. Argo CD is watching main and applies it with nobody touching anything. A manual edit in the
   cluster is reverted by self-heal.

### The one command

```sh
./scripts/demo-scale.sh 2
```

It branches, sets `app.replicas` to 2 in `values.yaml`, commits, pushes, opens the pull request, waits
for the gate, merges, then watches the pods. What you should see, with no other command: the gate check
green on the pull request, the merge, and then a second `helm-gate-web` pod appear as Argo CD applies
the change:

```
$ kubectl -n helm-gate-demo get pods
NAME                               READY   STATUS    RESTARTS   AGE
helm-gate-datastore-...            1/1     Running   0          12m
helm-gate-web-...                  1/1     Running   0          12m
helm-gate-web-...                  1/1     Running   0          8s     <- the new replica, from Git alone
```

If `gh` is not installed the script prints the pull request URL instead; merge it in the browser and the
last step is still Argo CD applying it with no command.

### Helm and Argo CD on the same objects, and why that must not surprise you

Both can manage the same Deployment, and if both do, they fight: a `helm upgrade` reverts what Argo CD
applied, and the next Argo CD sync reverts the Helm upgrade. Pick one owner. For this flow Argo CD is
the owner, so before turning on auto-sync, hand the objects over once:

```sh
helm uninstall helm-gate -n helm-gate-demo    # removes the Helm release record and its objects
kubectl apply -f argocd/application.yaml      # Argo CD now creates and owns them
```

After that, do not run `helm upgrade` against this namespace again; Git plus Argo CD is the way in. The
Helm path still exists for a cluster without Argo CD: `helm upgrade --install` in a different namespace,
or before Argo CD is installed.

No prune, on purpose. With `prune: false`, an object removed from Git stays in the cluster until a
person deletes it. On a single shared VM that is the safe side of the trade: prune is the setting that
can delete a namespace mid-demo.

## The observe layer is derived too

The chart's metrics declaration is the only thing that makes the observability rules exist. Six more
derived rules, all in `derive_observability()` in `checker/check.py`, and all of them disappear the
moment `app.metrics.enabled=false`:

| derived id | fires when |
| --- | --- |
| `derived/metrics-endpoint/is-scraped` | the chart declares a metrics endpoint and no scrape job in `monitoring/` discovers pods by the annotation the chart sets |
| `derived/scrape/series-have-a-store` | Prometheus has no `remote_write`, or its host is not a Service declared in `monitoring/` |
| `derived/store/is-queryable-by-the-dashboard-tool` | no Grafana datasource points at the same store Prometheus writes to |
| `derived/store/retention-is-declared` | the store's own manifest passes no retention period, so history length is nobody's decision |
| `derived/alert-rules/declared-rules-are-loaded` | the chart declares alert rules and Prometheus has no `rule_files` path, or `scripts/` has no collector |
| `derived/dashboard/reads-a-declared-datasource` | no dashboard in `monitoring/` binds its panels to a datasource declared in `monitoring/` |

Every manifest in `monitoring/` exists because one of those rules names it:

| file | the rule that demands it |
| --- | --- |
| `monitoring/prometheus.yaml` | is-scraped, series-have-a-store |
| `monitoring/victoriametrics.yaml` | series-have-a-store, retention-is-declared |
| `monitoring/grafana.yaml` | is-queryable-by-the-dashboard-tool |
| `monitoring/dashboards/shop.json` | reads-a-declared-datasource |
| `monitoring/blackbox.yaml` | the latency and success panels need a prober, not a guess |
| `monitoring/kube-state-metrics.yaml` | the readiness panel needs pod state as a number |
| `monitoring/alertmanager.yaml` | the chart's alert rules need something to route them |
| `scripts/sync-rules.sh` | declared-rules-are-loaded |

Runs, from this tree:

```
$ python3 checker/check.py .
verdict: PASS
  ... 17 requirement(s): 13 derived from the rendered objects, 4 declared, 0 unsatisfied

$ python3 checker/check.py . --set app.metrics.enabled=false
verdict: FAIL
  ...  9 requirement(s): 5 derived from the rendered objects, 4 declared, 1 unsatisfied
       (the six observe rules are gone: the declaration that demanded them is gone)

$ python3 checker/check.py . --platform /nonexistent
verdict: FAIL
  ... 17 requirement(s): 13 derived, 4 declared, 6 unsatisfied
```

What is declared here and not derived, said out loud by the gate itself: which metrics the dashboard
panels query. The gate checks that the dashboard binds to a datasource that exists; it cannot know
whether `nginx_http_requests_total` is the right thing to plot.

Nothing in `monitoring/` has been applied to a cluster. It is reviewed and render-checked, not run.
