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
| `verifier/verify.py` | the post-deploy half: asks the running system whether each declared signal is really there |
| `policy/policy.yaml` | the platform's policy: which signal classes are mandatory, and which exemptions are granted |
| `docs/post-deploy-validation.md` | what the post-deploy check validates, what it fails on, and what is still open |
| `docs/production-checks.md` | the production stage: health, anti-pattern review, the narrow cross-dependency check, and the question it leaves open |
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
python3 checker/check.py .                                  # PASS, exit 0
python3 checker/check.py . --set app.service.enabled=false   # FAIL, exit 1: two ports unreachable
python3 checker/check.py . --set app.metrics.enabled=false   # PASS: the metrics requirement does not apply
python3 checker/check.py examples/worker                     # PASS, a different app, zero code change
```

```
$ python3 checker/check.py .
verdict: PASS (10 requirement(s), none violated)
  ok   derived/Deployment/release-web/web/port-8080-reachable    port 8080 is reachable through a Service
       source: derived
  ok   health-endpoint                                           readinessProbe on web serves /healthz
       source: declared
  ok   datastore                                                 dependency datastore is in the rendered output (1 object(s), e.g. release-datastore)
       source: declared
  10 requirement(s): 6 derived from the rendered objects, 4 declared, 0 unsatisfied, 0 not applicable
```

Exit codes, one meaning each, and the first line of output says in words which happened:

| code | verdict | meaning |
| --- | --- | --- |
| 0 | `PASS` | every requirement held |
| 1 | `FAIL` | a requirement was violated, and nothing else went wrong |
| 2 | `INDETERMINATE` | nothing was checked: helm is missing, the chart did not render, or the effective values could not be read. Not a verdict on the chart. |
| 3 | `ERROR` | the checker itself failed or was called wrongly. Not a verdict on the chart. |

A violated requirement therefore never shares an exit code with an inability to check, and a broken
checker cannot be mistaken for a failing chart. CI treats 1 as "fix the chart" and 2 and 3 as "fix the
run", and says so in the log. helm is taken from `$HELM` or from `PATH` and nowhere else, so if it is
installed outside `PATH`, set `HELM=/path/to/helm`.

Supported kinds today: `probe`, `containerPort`, `volumeClaim`, `volumeMount`, `dependency`. An
unknown kind is reported, never silently passed.

Declared requirements are evaluated against the values helm actually rendered with, `--set` included,
so both halves of the report describe one configuration. The metrics run above is the case that used to
be wrong: the declared requirement reads `app.metrics.enabled`, `--set` turned metrics off, but the
declared half was reading `values.yaml` where it was still on, so the gate reported a missing metrics
port that the chart had been asked to remove. With one configuration source that requirement is
reported as `not applicable` and the run passes.

### The checker's own tests

```sh
python3 -m unittest discover -s tests -v     # 14 tests, needs helm on PATH
```

Each defect found in review has a test that fails without its fix. The small charts they need are
written into a temporary directory at test time, so the repository carries no fixture charts:

- exit codes: a violation is 1, missing helm is 2, an unrenderable chart is 2, bad arguments are 3,
  and each one says in words which happened
- one configuration source: a chart whose declared requirement reads a value the template does not
  use, so `--set` moves the requirement and not the render; reading `values.yaml` instead of the
  rendered values shows up as the wrong verdict. Plus the metrics-off run, which must not fail
- no silent replacement: `merge()` keeps the derived verdict on an id clash, and a dependency chart
  that is unpacked in `charts/` but renders nothing must be reported as violated
- unique ids: two Deployments that both have a container named `web` keep separate ids
- helm resolution: helm comes from `$HELM` or `PATH` only, so a guessed absolute path cannot make
  "helm is missing" impossible to produce

## Post-deploy validation

The checker judges the rendered objects, so it can prove a metrics port is declared and reachable and
nothing about whether anything is ever scraped. `verifier/verify.py` runs after the rollout and asks
the live system, per pod: is there a line from this pod's node in the log store, is this pod's own
startup line there, is node exporter's target for its node up, does kube-state-metrics hold a series
for its UID, is the app's target up on the declared port and path, is the exporter's success metric
there, is the declared alert rule loaded, and is every pod in the namespace one the chart accounts
for. Every answer comes from an API; `values.yaml` only supplies the list of questions.

```
$ python3 verifier/verify.py check --chart . --namespace helm-gate-demo --release helm-gate \
    --revision fec8f44 --k8s-api ... --metrics-url ... --logs-url ... --policy policy/policy.yaml
verdict: PASS (19 requirement(s) verified against live evidence, 3 exempt)
  ok   logs/web/helm-gate-web-7d9f-abcde/application-log-startup-line    the startup line 'start worker process' is in its own stream since the pod started
  ok   metrics/web/helm-gate-web-7d9f-abcde/application-metrics-target-up  the target for this pod is up, on port 9113 at /metrics
  ok   exporters/web/nginx/helm-gate-web-7d9f-abcde-success-metric       the success metric nginx_exporter_up is present for this pod
  skip exempt/datastore/applicationMetrics                              exempt: no metrics endpoint in the image (owner platform-team, expires 2027-06-30)
  22 requirement(s): 19 verified, 3 exempt (not verified), 0 violated, 0 unknown
```

Same four exit codes as the checker, same rule that an unreadable store is INDETERMINATE and never a
PASS. `--mode platform` writes a verdict record a promotion reads; `--mode hook` fails an Argo
PostSync hook instead. Details, the assumptions, and the two decisions left open are in
[`docs/post-deploy-validation.md`](docs/post-deploy-validation.md).

The production stage that runs after the same chart is promoted is in
`verifier/production.py`; what it checks and what it deliberately does not is
[`docs/production-checks.md`](docs/production-checks.md).

## Verified and not verified

Verified here, on a fresh clone of this repo, with Helm 3.16.3: the chart renders, both paths read the
same values, the gate passes on the chart, fails when a derived requirement stops being met, and
passes on a second unrelated chart with no code change. The checker's 14 tests pass here.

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

A chart may still declare requirements in `values.yaml`. Those are an addition on top of the derived
set, never the source of truth, and every line of the report says where the requirement came from:
`derived` or `declared`. A declared requirement cannot stand in for a derived one: if it reuses a
derived id, the derived verdict is kept and the clash is reported as a violated requirement
(`declared-id-collision/...`), so a chart cannot turn a failing derived check into a passing declared one.

Every derived id names the workload it belongs to, `derived/<kind>/<workload>/<container>/<rule>`, so
two workloads that both run a container called `web` produce two different ids instead of one silently
overwriting the other.

```
$ python3 checker/check.py .
verdict: PASS (10 requirement(s), none violated)
  ok   derived/Deployment/release-web/web/readinessProbe-targets-a-declared-port   readinessProbe points at port 'http', ...
  ok   derived/Deployment/release-web/web/port-8080-reachable                      port 8080 is reachable through a Service
  ok   derived/Service/release-web/selector-matches-a-pod                          Service selector matches a pod template
  ok   health-endpoint                                                             readinessProbe on web serves /healthz
       source: declared
  10 requirement(s): 6 derived from the rendered objects, 4 declared, 0 unsatisfied, 0 not applicable
```

A failure that comes only from the derived set, with no declared requirement involved:

```
$ python3 checker/check.py . --set app.service.enabled=false
verdict: FAIL (2 of 9 requirement(s) violated)
  MISS derived/Deployment/release-web/web/port-8080-reachable   port 8080 is not reachable through any Service
       source: derived
  MISS derived/Deployment/release-web/web/port-9090-reachable   port 9090 is not reachable through any Service
       source: derived
  9 requirement(s): 5 derived from the rendered objects, 4 declared, 2 unsatisfied, 0 not applicable
```

The same checker on the second chart, no edit to the checker and no requirement list to copy:

```
$ python3 checker/check.py examples/worker
verdict: PASS (7 requirement(s), none violated)
  7 requirement(s): 4 derived from the rendered objects, 3 declared, 0 unsatisfied, 0 not applicable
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
