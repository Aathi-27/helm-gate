#!/usr/bin/env bash
# Collect every chart's declared alert rules into the one ConfigMap Prometheus loads, then reload.
# This is a collector, not an operator: there is no Prometheus Operator on this cluster.
set -euo pipefail

MON_NS=${MON_NS:-monitoring}
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

mapfile -t PAIRS < <(kubectl get configmaps -A -l helm-gate/rules=true \
  -o jsonpath='{range .items[*]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}')

if [ "${#PAIRS[@]}" -eq 0 ]; then
  echo "no ConfigMaps labelled helm-gate/rules=true found" >&2
  exit 1
fi

for pair in "${PAIRS[@]}"; do
  ns=${pair%% *}
  cm=${pair##* }
  for key in $(kubectl -n "$ns" get configmap "$cm" -o json | jq -r '.data | keys[]'); do
    kubectl -n "$ns" get configmap "$cm" -o json | jq -r --arg k "$key" '.data[$k]' > "$OUT/$ns-$cm-$key.yml"
  done
done

kubectl -n "$MON_NS" create configmap prometheus-rules --from-file="$OUT" \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n "$MON_NS" rollout restart deployment/prometheus
kubectl -n "$MON_NS" rollout status deployment/prometheus --timeout=120s
echo "loaded $(ls "$OUT" | wc -l) rule file(s) from the charts"
