# Working in this repository

## What this is

One Helm chart (`Chart.yaml`, `name: shop`) for a small web app, and a gate that decides whether the
chart is allowed through. The chart declares what the app needs. The gate reads those declarations, and
what it can work out from the rendered objects, and returns a verdict.

There is also a second, unrelated chart in `examples/worker`, kept so that any change to the checker can
be proved not to be tied to the first app.

## What the gate guarantees, and what it must never do

The gate answers one question: does this chart satisfy the requirements it declares and the ones that can
be derived from what it renders. Four verdicts, and two of them are refusals that never exit 0:

- PASS (0), FAIL (1), BLOCKED (2, could not be verified), UNAUTHORISED (3, no valid signature or scope).

Rules that must not be broken by any change, including a change made by a model:

1. **The model never decides pass or fail.** `discovery/` proposes candidates. It is not imported by
   `checker/check.py`, it writes JSON, and `tests/test_discovery.py` asserts the verdict is identical
   before and after a discovery run.
2. **Every requirement traces to an artifact.** A requirement that cannot name the file and line, or the
   rendered object, that justifies it does not belong in the gate.
3. **A citation that cannot be resolved is dropped, not guessed.** If a candidate's path or line does not
   exist, or the cited line does not contain the value, it is dropped and logged. Never repair a citation
   silently.
4. **Unverifiable is not pass.** If the deployment is not the revision under test, or the chart cannot be
   rendered, the verdict is BLOCKED.
5. **Nothing in `monitoring/` or `checker/check.py` is changed to make a discovery result look better.**
   Those are the thing being measured.

## Commands that exist

```sh
helm template helm-gate .                 # render the chart, no cluster
python3 checker/check.py .                # the gate on this chart
python3 checker/check.py examples/worker  # the gate on the second chart
python3 -m pytest tests                   # the test suite, offline, no key needed
python3 -m discovery.discover --repo . --out candidates.json
python3 -m discovery.explain --requirement <id> --repo .
```

Cluster commands (they need a cluster; do not run them to test a code change):

```sh
helm upgrade --install helm-gate . -n helm-gate-demo --create-namespace
kubectl apply -f argocd/application.yaml
bash scripts/demo-scale.sh 2
```

`checker/check.py` needs `helm` on PATH and PyYAML. The tests need `pytest` and `helm`.

## Where the pieces sit, and why

- `checker/check.py` - the gate. `derive()` reads the rendered objects. `derive_observability()` adds the
  rules that exist only because the chart declared a metrics endpoint. `declared()` reads the chart's own
  `requirements` block. `merge()` lets a declared requirement override a derived one and says so in the
  report. This file decides, and nothing else does.
- `discovery/` - two passes, both outside the check path. `discover` reads the chart templates, the tests,
  the CI workflows and the README, and proposes candidates with citations. `explain` takes one
  requirement id and prints the chain: what was expected, what the gate found, and the file and line
  behind it. Neither can change a verdict; the separation is the point, because a model that can fail a
  build is a model that has to be trusted, and this one does not.
- `monitoring/` - the manifests that exist because a derived rule demands them. If you delete a rule, the
  manifest that answered it becomes unjustified, and the reverse is also true: a manifest with no rule
  behind it is a manifest someone added by hand.
- `argocd/application.yaml` - the Application. Automated sync with self-heal, no prune. Helm and Argo CD
  must not both own the same objects; see the README for the handover.

## Before you finish

Run `python3 checker/check.py .` and `python3 -m pytest tests`. If the gate's verdict changed, say which
requirement changed and why. If you could not verify something because there is no cluster, say that
plainly rather than describing it as working.
