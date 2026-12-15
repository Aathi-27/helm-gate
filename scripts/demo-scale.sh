#!/usr/bin/env bash
# One command for the demo: change a value, push it through the gate, merge, and let Argo CD
# apply it. The value is app.replicas, because the result is visible in kubectl output.
set -euo pipefail

N=${1:?usage: scripts/demo-scale.sh <replicas>}
BRANCH="demo/replicas-$N"

git checkout main
git pull --ff-only
git checkout -b "$BRANCH"
sed -i.bak -E "s/^(  replicas: ).*/\1$N/" values.yaml && rm -f values.yaml.bak
git diff --stat
git commit -am "demo: app.replicas=$N"
git push -u origin "$BRANCH"

if command -v gh >/dev/null 2>&1; then
  gh pr create --fill --base main --head "$BRANCH"
  gh pr checks --watch
  gh pr merge --squash --delete-branch
  echo
  echo "merged. Argo CD is watching main; this is the change arriving with no further command:"
  kubectl -n helm-gate-demo get pods -w
else
  echo
  echo "gh is not installed. Open the pull request GitHub printed above, wait for the helm-gate"
  echo "check to go green, merge it, then watch Argo CD apply it:"
  echo "  kubectl -n helm-gate-demo get pods -w"
fi
