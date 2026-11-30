#!/usr/bin/env bash
# Syncs the test datasets and waits until Knowledge has catalogued each one.
#
# Iceberg REST can fail the very first namespace write right after startup;
# a sync is idempotent, so each one is retried.
set -euo pipefail

IDENTITY_URL="${IDENTITY_URL:-http://localhost:8001}"
CONNECTIVITY_URL="${CONNECTIVITY_URL:-http://localhost:8002}"
KNOWLEDGE_URL="${KNOWLEDGE_URL:-http://localhost:8003}"
DATASETS="${DATASETS:-customers orders support_tickets reviews suppliers}"
SYNC_ATTEMPTS="${SYNC_ATTEMPTS:-5}"
RETRY_SECONDS="${RETRY_SECONDS:-5}"
CATALOG_WAIT_SECONDS="${CATALOG_WAIT_SECONDS:-30}"

TOKEN=$(curl -sf -X POST "$IDENTITY_URL/token" -H "Content-Type: application/json" \
  -d '{"principal_urn":"hl:acme:global:user:jdoe","client_secret":"jdoe-dev-secret"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

for dataset in $DATASETS; do
  echo "Syncing $dataset..."
  RESULT=""
  for attempt in $(seq 1 "$SYNC_ATTEMPTS"); do
    if RESULT=$(curl -sf -X POST "$CONNECTIVITY_URL/sync" -H "Authorization: Bearer $TOKEN" \
      -H "Content-Type: application/json" -d "{\"dataset\": \"$dataset\"}"); then
      break
    fi
    echo "  -> sync attempt $attempt failed"
    RESULT=""
    sleep "$RETRY_SECONDS"
  done
  if [ -z "$RESULT" ]; then
    echo "  -> $dataset sync failed $SYNC_ATTEMPTS times"
    exit 1
  fi
  echo "  -> $RESULT"
  DATASET_URN=$(echo "$RESULT" | python3 -c "import sys,json; print(json.load(sys.stdin)['dataset_urn'])")
  SNAPSHOT_ID=$(echo "$RESULT" | python3 -c "import sys,json; print(json.load(sys.stdin)['snapshot_id'])")

  converged=false
  for _ in $(seq 1 "$CATALOG_WAIT_SECONDS"); do
    MATCH=$(curl -sf "$KNOWLEDGE_URL/api/holon/catalog/datasets" -H "Authorization: Bearer $TOKEN" \
      | python3 -c "import sys,json; d=json.load(sys.stdin); print('yes' if any(x['urn']=='$DATASET_URN' and str(x['snapshot_id'])=='$SNAPSHOT_ID' for x in d) else 'no')" \
      || echo no)
    if [ "$MATCH" = "yes" ]; then
      echo "  -> catalogued"
      converged=true
      break
    fi
    sleep 1
  done
  if [ "$converged" != "true" ]; then
    echo "  -> $dataset never converged in Knowledge's catalog within ${CATALOG_WAIT_SECONDS}s"
    exit 1
  fi
done
