#!/usr/bin/env bash
# Smoke test for the lake, run as the pipeline role after `terraform apply`.
# Checks that the role can do what the pipeline needs, and is refused what it should not do.
#
#   ./infra/smoke_test.sh                 # uses AWS CLI profile fin-recon-pipeline (see `terraform output aws_cli_profile`)
#   PROFILE=other ./infra/smoke_test.sh
#
# Exits non-zero if any check fails. Leaves nothing behind except one test object under bronze/_smoke/
# (the role may add raw files but not delete them; the admin profile removes it at the end).
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROFILE="${PROFILE:-fin-recon-pipeline}"
ADMIN_PROFILE="${ADMIN_PROFILE:-default}"
BUCKET="$(terraform -chdir="$HERE/lake" output -raw lake_bucket)"
WORKGROUP="$(terraform -chdir="$HERE/lake" output -raw athena_workgroup)"
SILVER_DB="$(terraform -chdir="$HERE/lake" output -json glue_databases | python3 -c 'import json,sys; print(json.load(sys.stdin)["silver"])')"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
TMP="$(mktemp)"; echo "fin-recon smoke test $STAMP" > "$TMP"
FAILED=0

pass() { printf '  PASS  %s\n' "$1"; }
fail() { printf '  FAIL  %s\n' "$1"; FAILED=$((FAILED + 1)); }
aws_role() { aws --profile "$PROFILE" "$@"; }

expect_ok() {      # description, command...
  local what="$1"; shift
  if "$@" >/dev/null 2>"$TMP.err"; then pass "$what"; else fail "$what: $(tr '\n' ' ' < "$TMP.err" | cut -c1-200)"; fi
}
expect_denied() {  # description, command...
  local what="$1"; shift
  if "$@" >/dev/null 2>"$TMP.err"; then
    fail "$what: was allowed"
  elif grep -qiE 'AccessDenied|not authorized|UnauthorizedOperation' "$TMP.err"; then
    pass "$what (denied)"
  else
    fail "$what: failed for another reason: $(tr '\n' ' ' < "$TMP.err" | cut -c1-200)"
  fi
}

echo "Lake: s3://$BUCKET  workgroup: $WORKGROUP  profile: $PROFILE"

echo "Identity"
ARN="$(aws_role sts get-caller-identity --query Arn --output text 2>/dev/null)"
if [[ "$ARN" == *":assumed-role/fin-recon-pipeline/"* ]]; then pass "runs as the pipeline role"; else fail "expected the pipeline role, got: ${ARN:-nothing}"; fi

echo "S3: allowed"
expect_ok "write silver/"   aws_role s3 cp "$TMP" "s3://$BUCKET/silver/_smoke/$STAMP.txt"
expect_ok "read silver/"    aws_role s3 cp "s3://$BUCKET/silver/_smoke/$STAMP.txt" -
expect_ok "list silver/"    aws_role s3 ls "s3://$BUCKET/silver/"
expect_ok "delete silver/"  aws_role s3 rm "s3://$BUCKET/silver/_smoke/$STAMP.txt"
expect_ok "add to bronze/"  aws_role s3 cp "$TMP" "s3://$BUCKET/bronze/_smoke/$STAMP.txt"

echo "S3: refused"
expect_denied "delete from bronze/"        aws_role s3api delete-object --bucket "$BUCKET" --key "bronze/_smoke/$STAMP.txt"
expect_denied "write outside the layers"   aws_role s3 cp "$TMP" "s3://$BUCKET/outside/$STAMP.txt"
expect_denied "list the bucket root"       aws_role s3api list-objects-v2 --bucket "$BUCKET" --max-items 1
expect_denied "read the bucket policy"     aws_role s3api get-bucket-policy --bucket "$BUCKET"

echo "Glue"
expect_ok     "read $SILVER_DB"            aws_role glue get-database --name "$SILVER_DB"
expect_denied "create a database"          aws_role glue create-database --database-input "Name=smoke_$RANDOM"

echo "Athena"
QID="$(aws_role athena start-query-execution --work-group "$WORKGROUP" --query-string "SELECT 1 AS ok" \
       --query QueryExecutionId --output text 2>"$TMP.err")"
if [[ -n "$QID" && "$QID" != "None" ]]; then
  STATE=QUEUED
  for _ in $(seq 1 30); do
    STATE="$(aws_role athena get-query-execution --query-execution-id "$QID" --query QueryExecution.Status.State --output text)"
    [[ "$STATE" == SUCCEEDED || "$STATE" == FAILED || "$STATE" == CANCELLED ]] && break
    sleep 1
  done
  if [[ "$STATE" == SUCCEEDED ]]; then
    VAL="$(aws_role athena get-query-results --query-execution-id "$QID" --query 'ResultSet.Rows[1].Data[0].VarCharValue' --output text)"
    if [[ "$VAL" == "1" ]]; then pass "query in $WORKGROUP returns 1"; else fail "query returned '$VAL'"; fi
    OUT="$(aws_role athena get-query-execution --query-execution-id "$QID" --query QueryExecution.ResultConfiguration.OutputLocation --output text)"
    if [[ "$OUT" == "s3://$BUCKET/athena-results/"* ]]; then pass "results written under athena-results/"; else fail "results went to $OUT"; fi
  else
    fail "query in $WORKGROUP ended $STATE"
  fi
else
  fail "start query in $WORKGROUP: $(tr '\n' ' ' < "$TMP.err" | cut -c1-200)"
fi
expect_denied "query in another workgroup" aws_role athena start-query-execution --work-group primary --query-string "SELECT 1"

echo "Cleanup (admin profile)"
if aws --profile "$ADMIN_PROFILE" s3 rm "s3://$BUCKET/bronze/_smoke/$STAMP.txt" >/dev/null 2>&1; then
  pass "removed bronze test object"
else
  fail "could not remove s3://$BUCKET/bronze/_smoke/$STAMP.txt with profile $ADMIN_PROFILE"
fi
rm -f "$TMP" "$TMP.err"

echo
if (( FAILED == 0 )); then echo "All checks passed."; else echo "$FAILED check(s) failed."; fi
exit $(( FAILED > 0 ))
