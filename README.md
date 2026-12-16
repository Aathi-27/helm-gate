> **Cursor CLI installer.** `cursor-install.sh` at the repo root is the script served by
> https://cursor.com/install, committed here verbatim and unmodified. It is here because cursor.com is
> intercepted on the network this runs on, while downloads.cursor.com is a different host and is reachable.
> After cloning, run it from the clone:
>
> ```sh
> bash cursor-install.sh
> ```
>
> If it fails, that failure is the finding; the script has not been adjusted to work around anything.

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

## Discovery: candidates, never decisions

`discovery/` proposes candidate obligations from a repository's own artifacts: the chart templates,
the tests, the CI workflows and the README. It cannot change a verdict. The gate in `checker/` decides,
it never imports this package, and a test runs the gate before and after discovery to prove the verdict
does not move.

```
$ python -m discovery.discover --repo . --out candidates.json
mode: deterministic (no OPENAI_BASE_URL/OPENAI_API_KEY/MODEL set)
kept 2 candidate(s), dropped 1
  gate-must-pass                           declared README.md:14
  readme-declares-requirements             ambiguous README.md:13
wrote candidates.json
  dropped probe-path-{{: the cited value is a template expression, so there is no literal to check
```

Every candidate carries `id`, `subject`, `expectation`, `artifact` (path and line), `machine_checkable`
and `origin` (`derived`, `declared` or `ambiguous`). A candidate whose citation does not resolve to a
real file and a real line is dropped and logged, never emitted.

```
$ python -m discovery.explain --requirement derived/web/readinessProbe-targets-a-declared-port --repo .
requirement: derived/web/readinessProbe-targets-a-declared-port
expected:    no candidate with this id; the gate derived it from the rendered objects
evidence:    see the gate output below
found:       ok   derived/web/readinessProbe-targets-a-declared-port  readinessProbe points at port 'http', which the container declares
gate exit:   0 (0 pass, 1 fail, 2 indeterminate, 3 unauthorised)
```

Model access is `OPENAI_BASE_URL`, `OPENAI_API_KEY` and `MODEL`. Unset, discovery runs the deterministic
extractor and says so in `mode`; nothing needs a key to run or to test. When a model is configured it
proposes candidates too, and those go through exactly the same citation check.

Two honest limits. The deterministic extractor is deliberately shallow: on this chart it keeps two
candidates, because almost every value here is a template expression rather than a literal, and a
template expression is not a citation. And a proposal is not an obligation: the gate still only checks
what it can derive from the rendered objects, so discovery shortens the reading, it does not add a rule.
