#!/usr/bin/env bash
# End-to-end check against the running Compose stack: webhook -> Redis -> Celery worker ->
# PostgreSQL -> API. Used by CI and by `make smoke`.
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
KEY="$(docker compose exec -T web cat /tmp/demo-api-key)"

submit() {
  python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["email"]))' "$1" |
    curl -sS -X POST "$BASE/api/v1/inbound-emails/" \
      -H "Authorization: Api-Key $KEY" -H "Content-Type: application/json" --data @-
}

field() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

wait_for() {  # poll until the worker has finished with the email
  local id="$1" status
  for _ in $(seq 1 30); do
    status="$(curl -sS -H "Authorization: Api-Key $KEY" "$BASE/api/v1/inbound-emails/$id/" | field '["status"]')"
    if [[ "$status" != "received" && "$status" != "processing" ]]; then
      echo "$status"
      return
    fi
    sleep 1
  done
  echo "timeout"
}

expect() {
  local case_file="$1" want="$2" id got
  id="$(submit "evals/cases/$case_file" | field '["id"]')"
  got="$(wait_for "$id")"
  if [[ "$got" != "$want" ]]; then
    echo "FAIL $case_file: expected $want, got $got" >&2
    exit 1
  fi
  echo "ok   $case_file -> $got"
}

expect 01-po-match.json posted
expect 05-no-reference.json escalated
expect 09-resent-duplicate.json duplicate

retry="$(submit evals/cases/01-po-match.json | field '["created"]')"
[[ "$retry" == "False" ]] || { echo "FAIL webhook retry was ingested twice" >&2; exit 1; }
echo "ok   webhook retry ignored"

open="$(curl -sS -H "Authorization: Api-Key $KEY" "$BASE/api/v1/escalations/?status=open" | field '["count"]')"
[[ "$open" == "1" ]] || { echo "FAIL expected 1 open escalation, got $open" >&2; exit 1; }
echo "ok   1 escalation waiting for review"
echo "smoke test passed"
