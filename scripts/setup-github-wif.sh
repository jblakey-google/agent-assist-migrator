#!/usr/bin/env bash
# Idempotent setup script for GitHub Actions Workload Identity Federation (WIF)
# so contributors can run live GCP integration tests (`make test-live`) in CI.

set -euo pipefail

SRC_PROJECT=""
DST_PROJECT=""
REPO=""
BRANCH="main"
LOCATION="global"
CES_LOCATION="us"
POOL_ID="github-actions"
PROVIDER_ID="github-provider"
SA_ID="aa-migrate-ci"
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: scripts/setup-github-wif.sh --src-project <id> --dst-project <id> [options]

Configures keyless GCP Workload Identity Federation (WIF), a CI Service Account
with required IAM roles on both projects, and GitHub Actions secrets/variables
for .github/workflows/integration.yml.

Options:
  --src-project <id>     Source GCP sandbox project ID (required)
  --dst-project <id>     Destination/host GCP sandbox project ID (required)
  --repo <owner/repo>    GitHub repo slug (defaults to gh/git origin remote)
  --branch <name>        Allowed git branch for OIDC tokens (default: main)
  --location <loc>       Default AA_MIGRATE_LOCATION (default: global)
  --ces-location <loc>   Default AA_MIGRATE_CES_LOCATION (default: us)
  --pool-id <id>         WIF pool ID (default: github-actions)
  --provider-id <id>     WIF OIDC provider ID (default: github-provider)
  --sa-id <id>           Service account ID (default: aa-migrate-ci)
  --dry-run              Print commands without executing them
  -h, --help             Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --src-project)
      SRC_PROJECT="${2:?missing value}"
      shift 2
      ;;
    --dst-project)
      DST_PROJECT="${2:?missing value}"
      shift 2
      ;;
    --repo)
      REPO="${2:?missing value}"
      shift 2
      ;;
    --branch)
      BRANCH="${2:?missing value}"
      shift 2
      ;;
    --location)
      LOCATION="${2:?missing value}"
      shift 2
      ;;
    --ces-location)
      CES_LOCATION="${2:?missing value}"
      shift 2
      ;;
    --pool-id)
      POOL_ID="${2:?missing value}"
      shift 2
      ;;
    --provider-id)
      PROVIDER_ID="${2:?missing value}"
      shift 2
      ;;
    --sa-id)
      SA_ID="${2:?missing value}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "${SRC_PROJECT}" || -z "${DST_PROJECT}" ]]; then
  echo "Error: --src-project and --dst-project are required." >&2
  usage >&2
  exit 2
fi

if [[ -z "${REPO}" ]]; then
  if command -v gh >/dev/null 2>&1; then
    REPO="$(gh repo view --json nameWithOwner -q .nameWithOwner 2>/dev/null || true)"
  fi
  if [[ -z "${REPO}" ]]; then
    remote_url="$(git remote get-url origin 2>/dev/null || true)"
    REPO="$(printf '%s' "${remote_url}" | sed -E 's#^.*github\.com[:/]([^/]+/[^/.]+)(\.git)?$#\1#')"
  fi
fi

if [[ -z "${REPO}" || "${REPO}" != */* ]]; then
  echo "Error: could not infer --repo <owner/repo>; pass it explicitly." >&2
  exit 2
fi

run_cmd() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

SA_EMAIL="${SA_ID}@${DST_PROJECT}.iam.gserviceaccount.com"

echo "Configuring WIF for repo '${REPO}' (branch '${BRANCH}')"
echo "  SRC_PROJECT=${SRC_PROJECT}"
echo "  DST_PROJECT=${DST_PROJECT} (WIF host)"
echo "  SA_EMAIL=${SA_EMAIL}"

# 1. Enable required IAM/STS APIs
run_cmd gcloud services enable \
  iam.googleapis.com \
  iamcredentials.googleapis.com \
  sts.googleapis.com \
  --project="${DST_PROJECT}"

# 2. Create Workload Identity Pool (idempotent)
if [[ "${DRY_RUN}" -eq 1 ]] || ! gcloud iam workload-identity-pools describe "${POOL_ID}" \
    --project="${DST_PROJECT}" --location="global" >/dev/null 2>&1; then
  run_cmd gcloud iam workload-identity-pools create "${POOL_ID}" \
    --project="${DST_PROJECT}" \
    --location="global" \
    --display-name="GitHub Actions"
fi

# 3. Create OIDC Provider restricted to repo + branch (idempotent)
ATTR_MAP="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref"
ATTR_COND="assertion.repository=='${REPO}' && assertion.ref=='refs/heads/${BRANCH}'"
if [[ "${DRY_RUN}" -eq 1 ]] || ! gcloud iam workload-identity-pools providers describe "${PROVIDER_ID}" \
    --project="${DST_PROJECT}" --location="global" \
    --workload-identity-pool="${POOL_ID}" >/dev/null 2>&1; then
  run_cmd gcloud iam workload-identity-pools providers create-oidc "${PROVIDER_ID}" \
    --project="${DST_PROJECT}" \
    --location="global" \
    --workload-identity-pool="${POOL_ID}" \
    --display-name="GitHub OIDC" \
    --attribute-mapping="${ATTR_MAP}" \
    --attribute-condition="${ATTR_COND}" \
    --issuer-uri="https://token.actions.githubusercontent.com"
else
  run_cmd gcloud iam workload-identity-pools providers update-oidc "${PROVIDER_ID}" \
    --project="${DST_PROJECT}" \
    --location="global" \
    --workload-identity-pool="${POOL_ID}" \
    --attribute-mapping="${ATTR_MAP}" \
    --attribute-condition="${ATTR_COND}"
fi

# 4. Create CI Service Account (idempotent)
if [[ "${DRY_RUN}" -eq 1 ]] || ! gcloud iam service-accounts describe "${SA_EMAIL}" \
    --project="${DST_PROJECT}" >/dev/null 2>&1; then
  run_cmd gcloud iam service-accounts create "${SA_ID}" \
    --project="${DST_PROJECT}" \
    --display-name="aa-migrate GitHub CI"
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
  DST_PROJECT_NUM="<DST_PROJECT_NUMBER>"
else
  DST_PROJECT_NUM="$(gcloud projects describe "${DST_PROJECT}" --format='value(projectNumber)')"
fi

WIF_PROVIDER_NAME="projects/${DST_PROJECT_NUM}/locations/global/workloadIdentityPools/${POOL_ID}/providers/${PROVIDER_ID}"
WIF_MEMBER="principalSet://iam.googleapis.com/projects/${DST_PROJECT_NUM}/locations/global/workloadIdentityPools/${POOL_ID}/attribute.repository/${REPO}"

run_cmd gcloud iam service-accounts add-iam-policy-binding "${SA_EMAIL}" \
  --project="${DST_PROJECT}" \
  --role="roles/iam.workloadIdentityUser" \
  --member="${WIF_MEMBER}" \
  --condition=None \
  --quiet

# 5. Grant required roles on both sandbox projects
PROJECTS=("${DST_PROJECT}")
if [[ "${SRC_PROJECT}" != "${DST_PROJECT}" ]]; then
  PROJECTS=("${SRC_PROJECT}" "${DST_PROJECT}")
fi

for proj in "${PROJECTS[@]}"; do
  for role in \
    roles/dialogflow.admin \
    roles/ces.admin \
    roles/pubsub.admin \
    roles/serviceusage.serviceUsageConsumer; do
    run_cmd gcloud projects add-iam-policy-binding "${proj}" \
      --member="serviceAccount:${SA_EMAIL}" \
      --role="${role}" \
      --condition=None \
      --quiet
  done
done

# 6. Configure GitHub Actions Secrets and Variables
run_cmd gh secret set GCP_WORKLOAD_IDENTITY_PROVIDER --repo "${REPO}" --body "${WIF_PROVIDER_NAME}"
run_cmd gh secret set GCP_SERVICE_ACCOUNT --repo "${REPO}" --body "${SA_EMAIL}"
run_cmd gh variable set AA_MIGRATE_SRC_PROJECT --repo "${REPO}" --body "${SRC_PROJECT}"
run_cmd gh variable set AA_MIGRATE_DST_PROJECT --repo "${REPO}" --body "${DST_PROJECT}"
run_cmd gh variable set AA_MIGRATE_LOCATION --repo "${REPO}" --body "${LOCATION}"
run_cmd gh variable set AA_MIGRATE_CES_LOCATION --repo "${REPO}" --body "${CES_LOCATION}"

echo "Done. Trigger live tests via: gh workflow run integration.yml --repo ${REPO}"
