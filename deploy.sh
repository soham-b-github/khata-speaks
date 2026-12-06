#!/usr/bin/env bash
# One-command Cloud Run deploy with credit-safe limits.
#   MODE=vertex : uses Vertex AI with the service account, no API key at all (default, recommended)
#   MODE=key    : uses a Gemini API key from the coupon project, stored in Secret Manager
# Usage:  PROJECT_ID=my-proj ./deploy.sh                          (vertex mode)
#         PROJECT_ID=my-proj MODE=key COUPON_KEY=xxxx ./deploy.sh  (key mode)
set -euo pipefail
: "${PROJECT_ID:?set PROJECT_ID}"
MODE="${MODE:-vertex}"
if [ "$MODE" = "vertex" ]; then REGION="${REGION:-us-central1}"; else REGION="${REGION:-asia-south1}"; fi
SERVICE="${SERVICE:-khata-speaks}"
gcloud config set project "$PROJECT_ID"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com aiplatform.googleapis.com
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
# Cloud Build now runs as the default compute service account; give it the roles it needs (idempotent).
for ROLE in roles/cloudbuild.builds.builder roles/storage.objectViewer roles/artifactregistry.writer roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$SA" --role="$ROLE" --condition=None >/dev/null
done
echo "Waiting 30 s for IAM changes to propagate..."; sleep 30
COMMON="GEMINI_LIVE_MODEL=gemini-3.8-live,GEMINI_API_VERSION=v1beta,MAX_SESSION_SECONDS=180,MAX_SESSIONS=3,PER_IP_PER_HOUR=8,DAILY_SESSION_CAP=120,SILENCE_MS=400"
if [ "$MODE" = "key" ]; then
  : "${COUPON_KEY:?export COUPON_KEY=<Gemini API key created in the coupon project>}"
  if gcloud secrets describe gemini-coupon-key >/dev/null 2>&1; then
    printf '%s' "$COUPON_KEY" | gcloud secrets versions add gemini-coupon-key --data-file=-
  else
    printf '%s' "$COUPON_KEY" | gcloud secrets create gemini-coupon-key --data-file=-
  fi
  gcloud secrets add-iam-policy-binding gemini-coupon-key \
    --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor >/dev/null
  AUTH=(--set-secrets "GEMINI_API_KEY_COUPON=gemini-coupon-key:latest" --set-env-vars "USE_COUPON_KEY=1,$COMMON")
else
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SA" --role=roles/aiplatform.user >/dev/null
  AUTH=(--set-env-vars "USE_VERTEX=1,GOOGLE_CLOUD_PROJECT=$PROJECT_ID,GOOGLE_CLOUD_LOCATION=$REGION,$COMMON")
fi
gcloud run deploy "$SERVICE" --source . --region "$REGION" --allow-unauthenticated \
  --cpu 1 --memory 512Mi --concurrency 8 --min-instances 0 --max-instances 1 --timeout 600 --cpu-boost "${AUTH[@]}"
echo; echo "Service URL:"; gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)'
