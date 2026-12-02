#!/usr/bin/env bash
# sales0 hosted deploy: Cloud Run service `sales0` + database role/secrets on the EXISTING Cloud SQL instance.
#
#   deploy/deploy.sh                 DRY RUN (default): prints every command, executes nothing, touches no cloud resource
#   deploy/deploy.sh --apply         runs them (the orchestrator does this after the resource list is approved)
#   deploy/deploy.sh --step secrets  only one step: secrets | db-user | bucket | deploy | verify  (repeatable)
#   deploy/deploy.sh rollback [REVISION]   print (or with --apply run) the traffic switch back to a revision
#
# Idempotent: every command is guarded ("create only if missing"), so re-running never rotates a secret or
# re-creates a role. Secret VALUES are generated on the fly and piped into Secret Manager; they are never printed.
# Creates ONLY: role sales0_app on ai-agent-db, secrets sales0-*, bucket sales0-files (deck
# PDFs; objectAdmin on THAT bucket only for the runtime SA sales0-run@; bucket + IAM already exist, the step only checks them), Cloud Run service sales0. No Cloud Scheduler, no new
# Cloud SQL instance. The database `sales0` itself is created by the app at first boot (see docs/deploy.md).
set -euo pipefail

PROJECT="${PROJECT:-ai-agent-boilerplate0}"
PROJECT_NUMBER="${PROJECT_NUMBER:-870371939888}"
REGION="${REGION:-us-central1}"
INSTANCE="${INSTANCE:-ai-agent-db}"
DB_HOST="${DB_HOST:-10.110.112.7}"                       # ai-agent-db private IP (Direct VPC egress, like the sibling services)
# Runtime identity of the Cloud Run service: a dedicated account with secretAccessor on the sales0-* secrets and
# storage.objectAdmin on gs://sales0-files only (created in the infra repo). NOT the default compute account.
SA="${SA:-sales0-run@ai-agent-boilerplate0.iam.gserviceaccount.com}"
SERVICE="${SERVICE:-sales0}"
DB_NAME="${DB_NAME:-sales0}"
DB_USER="${DB_USER:-sales0_app}"
PUBLIC_URL="${PUBLIC_URL:-https://sales0.smalltech.in}"   # the public domain; the Cloud Run run.app URL is turned off
GOOGLE_CLIENT_SECRET_FILE="${GOOGLE_CLIENT_SECRET_FILE:-data/google_client_secret.json}"
BUCKET="${BUCKET:-sales0-files}"   # outreach attachments (deck PDFs), SALES0_ATTACHMENTS_BUCKET (bucket exists)
# Zer0 identity (docs/zer0-identity.md): "Sign in with Google" via Zer0 is the ONLY login and every MCP tools/call needs
# a valid X-Zer0-Identity. Always on: the app refuses to boot in hosted mode without these and the secret
# sales0-zer0-client-secret (create it with step secrets and SALES0_ZER0_CLIENT_SECRET set).
ZER0_ISSUER="${ZER0_ISSUER:-https://zer0.smalltech.in}"
ZER0_TENANT="${ZER0_TENANT:-smalltech}"
ZER0_CLIENT_ID="${ZER0_CLIENT_ID:-sales0}"
# AI provider set by the deployment (docs/deploy.md "AI provider: router0"): once Secret Manager secret
# sales0-router0-api-key has an enabled version, the service gets SALES0_LLM_API_KEY from it plus SALES0_LLM_BASE_URL,
# and uses router0 (an OpenAI-compatible gateway) with SALES0_LLM_MODEL (default claude-haiku-5-5) for everything.
LLM_BASE_URL="${LLM_BASE_URL:-https://api.router0.smalltech.in/v1}"
LLM_SECRET="${LLM_SECRET:-sales0-router0-api-key}"

APPLY=0
STEPS=()
ACTION="deploy"
ROLLBACK_REV=""
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --step) shift; STEPS+=("$1") ;;
    rollback) ACTION="rollback"; if [ $# -gt 1 ] && [[ "$2" != --* ]]; then shift; ROLLBACK_REV="$1"; fi ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
[ ${#STEPS[@]} -eq 0 ] && STEPS=(secrets db-user bucket deploy verify)

if [ "$APPLY" -eq 1 ]; then echo "# MODE: APPLY (executing)"; else echo "# MODE: DRY RUN (nothing is executed; pass --apply to run)"; fi
echo "# project=$PROJECT region=$REGION instance=$INSTANCE service=$SERVICE db=$DB_NAME role=$DB_USER"

run() {  # print the command exactly as it will run; execute it only with --apply
  echo "\$ $*"
  if [ "$APPLY" -eq 1 ]; then eval "$*"; fi
}
note() { echo "# $*"; }

secret_from_cmd() {  # secret_from_cmd NAME "value-generating command"  -> create-if-missing, never rotate
  local name="$1" gen="$2"
  # An empty/failed generator must never create an empty secret, hence VALUE=... && [ -n ] && create.
  run "gcloud secrets describe $name --project $PROJECT >/dev/null 2>&1 || { VALUE=\"\$($gen)\" && [ -n \"\$VALUE\" ] && printf %s \"\$VALUE\" | gcloud secrets create $name --project $PROJECT --replication-policy=automatic --data-file=-; }"
}
secret_access() {  # grant the runtime service account read access to ONE new secret
  run "gcloud secrets add-iam-policy-binding $1 --project $PROJECT --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor >/dev/null"
}

step_secrets() {
  note "step: secrets (create-if-missing; values never printed)"
  secret_from_cmd sales0-db-password   "printf '%s-Aa1' \"\$(openssl rand -base64 24 | tr -d '/+=\\n')\""
  secret_from_cmd sales0-secret-key    "openssl rand -base64 48 | tr -d '\\n'"
  secret_from_cmd sales0-worker-token  "openssl rand -base64 36 | tr -d '\\n'"
  secret_from_cmd sales0-mcp-token     "openssl rand -base64 36 | tr -d '\\n'"  # bearer token for POST /mcp (Zer0)
  note "needs env SALES0_ANTHROPIC_API_KEY (and SALES0_ANTHROPIC_WORKSPACE_ID if the key is not workspace-scoped) when the secret does not exist yet"
  secret_from_cmd sales0-anthropic-api-key "printf %s \"\${SALES0_ANTHROPIC_API_KEY:?set SALES0_ANTHROPIC_API_KEY}\""
  secret_from_cmd sales0-anthropic-workspace-id "printf %s \"\${SALES0_ANTHROPIC_WORKSPACE_ID:?set SALES0_ANTHROPIC_WORKSPACE_ID}\""
  note "Google OAuth web client JSON (redirect URI: $PUBLIC_URL/oauth/google/callback), from \$GOOGLE_CLIENT_SECRET_FILE=$GOOGLE_CLIENT_SECRET_FILE"
  run "gcloud secrets describe sales0-google-client-secret --project $PROJECT >/dev/null 2>&1 || gcloud secrets create sales0-google-client-secret --project $PROJECT --replication-policy=automatic --data-file=$GOOGLE_CLIENT_SECRET_FILE"
  for s in sales0-db-password sales0-secret-key sales0-worker-token sales0-mcp-token sales0-anthropic-api-key \
           sales0-anthropic-workspace-id sales0-google-client-secret; do
    secret_access "$s"
  done
  note "sales0-secret-key-previous exists only while SALES0_SECRET_KEY is being rotated (docs/deploy.md); never created here"
  run "gcloud secrets describe sales0-secret-key-previous --project $PROJECT >/dev/null 2>&1 && gcloud secrets add-iam-policy-binding sales0-secret-key-previous --project $PROJECT --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor >/dev/null || true"
  if [ -n "${SALES0_ZER0_CLIENT_SECRET:-}" ]; then
    note "Zer0 OIDC client secret for client '$ZER0_CLIENT_ID' (from env SALES0_ZER0_CLIENT_SECRET; the value Zer0 registered)"
    secret_from_cmd sales0-zer0-client-secret "printf %s \"\$SALES0_ZER0_CLIENT_SECRET\""
    secret_access sales0-zer0-client-secret
  else
    note "skipping sales0-zer0-client-secret (set SALES0_ZER0_CLIENT_SECRET to create it; the deploy mounts it and hosted mode refuses to boot without it)"
  fi
}

step_db_user() {
  note "step: db-user (role only; the app creates database '$DB_NAME' itself on first boot and so owns it)"
  run "gcloud sql users list --instance $INSTANCE --project $PROJECT --format='value(name)' | grep -qx $DB_USER || gcloud sql users create $DB_USER --instance $INSTANCE --project $PROJECT --password \"\$(gcloud secrets versions access latest --secret sales0-db-password --project $PROJECT)\""
}

step_bucket() {
  note "step: bucket (deck PDFs in gs://$BUCKET - already created with its IAM; describe-or-create keeps a re-run a no-op:"
  note "$REGION, Standard, uniform access, public access prevention enforced; roles/storage.objectAdmin for $SA on THIS bucket only; env var on the service)"
  run "gcloud storage buckets describe gs://$BUCKET --project $PROJECT >/dev/null 2>&1 || gcloud storage buckets create gs://$BUCKET --project $PROJECT --location $REGION --default-storage-class STANDARD --uniform-bucket-level-access --public-access-prevention"
  run "gcloud storage buckets get-iam-policy gs://$BUCKET --project $PROJECT --format=json | grep -q 'serviceAccount:$SA' || gcloud storage buckets add-iam-policy-binding gs://$BUCKET --project $PROJECT --member=serviceAccount:$SA --role=roles/storage.objectAdmin >/dev/null"
  run "gcloud run services describe $SERVICE --project $PROJECT --region $REGION >/dev/null 2>&1 && gcloud run services update $SERVICE --project $PROJECT --region $REGION --update-env-vars SALES0_ATTACHMENTS_BUCKET=$BUCKET || true"
}

step_deploy() {
  if [ -z "$ZER0_ISSUER" ] || [ -z "$ZER0_TENANT" ] || [ -z "$ZER0_CLIENT_ID" ]; then
    echo "ZER0_ISSUER, ZER0_TENANT and ZER0_CLIENT_ID must be set: Sign in with Google via Zer0 is the only login" >&2
    exit 2
  fi
  local zer0_env=",SALES0_ZER0_ISSUER=$ZER0_ISSUER,SALES0_ZER0_TENANT=$ZER0_TENANT,SALES0_ZER0_CLIENT_ID=$ZER0_CLIENT_ID"
  local zer0_secret=",SALES0_ZER0_CLIENT_SECRET=sales0-zer0-client-secret:latest"
  # Key rotation (docs/deploy.md "Rotating SALES0_SECRET_KEY"): mount the OLD key only while the secret
  # sales0-secret-key-previous exists with an enabled version; decided when the command runs (so a dry run stays
  # offline). Deleting the secret and deploying again removes the variable (--set-secrets replaces the whole set).
  local prev_secret="\$(gcloud secrets versions describe latest --secret sales0-secret-key-previous --project $PROJECT --format='value(state)' 2>/dev/null | grep -qx ENABLED && echo ,SALES0_SECRET_KEY_PREVIOUS=sales0-secret-key-previous:latest)"
  note "SALES0_SECRET_KEY_PREVIOUS is mounted from sales0-secret-key-previous only if that secret exists (key rotation)"
  # router0: decided when the command runs, like the key above (a dry run stays offline). The secret's value is never read.
  local llm_on="gcloud secrets versions list $LLM_SECRET --project $PROJECT --filter=state=ENABLED --limit 1 --format='value(name)' 2>/dev/null | grep -q ."
  local llm_secret="\$($llm_on && echo ,SALES0_LLM_API_KEY=$LLM_SECRET:latest)"
  local llm_env="\$($llm_on && echo ,SALES0_LLM_BASE_URL=$LLM_BASE_URL)"
  note "SALES0_LLM_API_KEY ($LLM_SECRET) and SALES0_LLM_BASE_URL=$LLM_BASE_URL are set only if $LLM_SECRET has an enabled version (then the app uses router0)"
  note "Zer0 sign-in (issuer $ZER0_ISSUER, tenant $ZER0_TENANT, client $ZER0_CLIENT_ID); $PUBLIC_URL/auth/zer0/callback must be registered in Zer0"
  note "step: deploy (Cloud Build from ./Dockerfile into Artifact Registry repo cloud-run-source-deploy, then Cloud Run)"
  note "Direct VPC egress to the private Cloud SQL IP, same as glitch-api: --network/--subnet default, private-ranges-only"
  run "gcloud run deploy $SERVICE --project $PROJECT --region $REGION --source . \\
    --service-account $SA \\
    --allow-unauthenticated --no-default-url --port 8080 \\
    --min-instances 0 --max-instances 1 --timeout 900 --concurrency 10 --cpu 1 --memory 1Gi --cpu-boost \\
    --network default --subnet default --vpc-egress private-ranges-only \\
    --set-env-vars SALES0_MODE=hosted,SALES0_DB_HOST=$DB_HOST,SALES0_DB_NAME=$DB_NAME,SALES0_DB_USER=$DB_USER,SALES0_DB_SSLMODE=require,SALES0_PUBLIC_BASE_URL=$PUBLIC_URL,SALES0_ALLOWED_HOSTS=sales0.smalltech.in,SALES0_GOOGLE_CLIENT_SECRET_PATH=/secrets/google/google_client_secret.json,SALES0_ATTACHMENTS_BUCKET=$BUCKET,SALES0_SHEET_CLIENT_SOURCING_ID=1xUdfMXUKFRNd3RXTq-PAynlbFqyI5sfWUtEHDtlw3ag$zer0_env$llm_env \\
    --set-secrets SALES0_DB_PASSWORD=sales0-db-password:latest,SALES0_SECRET_KEY=sales0-secret-key:latest,SALES0_WORKER_TOKEN=sales0-worker-token:latest,SALES0_MCP_TOKEN=sales0-mcp-token:latest,SALES0_ANTHROPIC_API_KEY=sales0-anthropic-api-key:latest,SALES0_ANTHROPIC_WORKSPACE_ID=sales0-anthropic-workspace-id:latest,/secrets/google/google_client_secret.json=sales0-google-client-secret:latest$zer0_secret$prev_secret$llm_secret"
}

step_verify() {
  note "step: verify (read-only)"
  run "gcloud run services describe $SERVICE --project $PROJECT --region $REGION --format='value(status.url)'"
  run "curl -fsS $PUBLIC_URL/api/health"
  note "register $PUBLIC_URL/oauth/google/callback as an authorised redirect URI on the Google OAuth web client"
  note "sign in: $PUBLIC_URL/login -> Sign in with Google (via Zer0); roles follow Zer0"
  note "laptop worker: SALES0_WORKER_SERVER_URL=$PUBLIC_URL SALES0_WORKER_TOKEN=\$(gcloud secrets versions access latest --secret sales0-worker-token --project $PROJECT) uv run sales0 worker"
}

step_rollback() {
  if [ -z "$ROLLBACK_REV" ]; then
    note "rollback: list revisions, then re-run with 'rollback <REVISION>'"
    run "gcloud run revisions list --service $SERVICE --project $PROJECT --region $REGION --limit 5"
  else
    note "rollback: send 100% of traffic to $ROLLBACK_REV (the database is NOT rolled back; see docs/deploy.md)"
    run "gcloud run services update-traffic $SERVICE --project $PROJECT --region $REGION --to-revisions $ROLLBACK_REV=100"
  fi
}

if [ "$ACTION" = "rollback" ]; then step_rollback; exit 0; fi
for s in "${STEPS[@]}"; do
  case "$s" in
    secrets) step_secrets ;;
    db-user) step_db_user ;;
    bucket) step_bucket ;;
    deploy) step_deploy ;;
    verify) step_verify ;;
    *) echo "unknown step: $s" >&2; exit 2 ;;
  esac
done
note "done"
