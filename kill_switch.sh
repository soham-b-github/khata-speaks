#!/usr/bin/env bash
# Emergency stop / restart of public access.   ./kill_switch.sh off   |   ./kill_switch.sh on
set -euo pipefail
SERVICE="${SERVICE:-khata-speaks}"; REGION="${REGION:-asia-south1}"
if [ "${1:-}" = "off" ]; then
  gcloud run services remove-iam-policy-binding "$SERVICE" --region "$REGION" --member=allUsers --role=roles/run.invoker
else
  gcloud run services add-iam-policy-binding "$SERVICE" --region "$REGION" --member=allUsers --role=roles/run.invoker
fi
