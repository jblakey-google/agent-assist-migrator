# `agent-assist-migrator` (`aa-migrate`)

> **Experimental**: Utility scripts and CLI to facilitate exporting, diffing, planning, and migrating **Dialogflow Conversation Profiles**, **Companion Agents**, **Companion Agent Workflows**, **Generators**, **Tools**, and **Knowledge Bases** across GCP projects and regions.

Built to bridge environments (e.g. `dev -> staging -> prod`) with topological dependency ordering, automatic ID/project/location rewriting, redacted-secret preflight checks, and idempotent updates.

---

## Supported Resources & Topological Import Order

`aa-migrate` resolves the dependency graph of a `ConversationProfile` and imports resources in strict topological order:

1. **Knowledge Bases & Documents** (`projects/*/locations/*/knowledgeBases/*` + `/documents/*`)
2. **Dialogflow Tools** (`projects/*/locations/*/tools/*`, preserves `toolId` when `--preserve-ids` is enabled)
3. **CES Apps** *(optional via `--include-ces-apps`, `--add-missing-tools`)* (`ces.googleapis.com/v1beta` `exportApp` / `importApp` + missing `tools`/`toolsets`)
4. **Companion Agent Workflows** (`projects/*/locations/*/companionAgentWorkflows/*`, preserves `companionAgentWorkflowId`, topologically sorts & publishes `NESTED_WORKFLOW` children before parents, gracefully skipped with a warning if target returns `404 UNIMPLEMENTED`)
5. **Generators** (`projects/*/locations/*/generators/*`, preserves `generatorId`)
6. **Companion Agents** (`projects/*/locations/*/companionAgents/*`, preserves `companionAgentId`)
7. **Conversation Profiles** (`projects/*/locations/*/conversationProfiles/*`, matched by `displayName` or `mapping.json` since the API assigns new profile IDs on creation)

---

## Installation

Requires **Python 3.11+** and **Google Cloud SDK (`gcloud`)** (or `GOOGLE_OAUTH_ACCESS_TOKEN`). Zero third-party runtime dependencies.

```bash
# Run directly with uv
uv run aa-migrate --help

# Or install editable into a local environment
uv sync
```

---

## Authentication

By default (`--auth-mode auto`), `aa-migrate` checks:
1. `GOOGLE_OAUTH_ACCESS_TOKEN` or `GCP_ACCESS_TOKEN` environment variable
2. Application Default Credentials (`gcloud auth application-default print-access-token` — required for gated `v2beta1` endpoints like `companionAgentWorkflows`)
3. Standard gcloud user credentials (`gcloud auth print-access-token`)

Every request sends `x-goog-user-project` (defaults to the source/target project, override with `--quota-project`) and routes to the matching regional endpoint (`https://{location}-dialogflow.googleapis.com` or `https://dialogflow.googleapis.com` for `global`).

---

## Quickstart Workflows

### 1. Export a Conversation Profile & All Dependencies

Export a specific profile (by ID, full resource name, or `displayName`) and automatically crawl its Companion Agent, Generators, Tools, Knowledge Bases, and Workflows into a Git-friendly directory bundle:

```bash
aa-migrate export \
  --project my-dev-project \
  --location us \
  --profile 12345678-abcd-efgh-ijkl-1234567890ab \
  --out ./bundles/dev-en
```

Or export everything in a project/location to a single JSON file:

```bash
aa-migrate export \
  --project my-dev-project \
  --location us \
  --all \
  --include-ces-apps \
  --out ./bundles/dev-us.json
```

### 2. Generate Environment Mapping Template (`mapping.json`)

Discover all external references (Pub/Sub topics, CES apps/tools, CX agents, Vertex AI Search DataStores, Service Directory services, redacted tool API keys) and emit a starter `mapping.json`:

```bash
aa-migrate init-map \
  --bundle ./bundles/dev-en \
  --target-project my-staging-project \
  --target-location us \
  --out ./mapping-staging.json
```

Secrets use `${ENV_VAR}` placeholders so raw credentials never touch Git:

```json
{
  "resource_map": {
    "projects/my-dev-project/topics/aa-events": "projects/my-staging-project/topics/aa-events"
  },
  "ces_app_map": {
    "projects/my-dev-project/locations/us/apps/dev-app": "projects/my-staging-project/locations/us/apps/staging-app"
  },
  "string_replacements": {
    "https://dev.example.com": "https://staging.example.com"
  },
  "secret_overrides": {
    "projects/my-dev-project/locations/us/tools/my-tool": {
      "openApiSpec.authentication.apiKeyConfig.apiKey": "${STAGING_TOOL_API_KEY}"
    }
  }
}
```

### 3. Dry-Run Plan & Semantic Diff

Inspect exact `CREATE` / `UPDATE` / `SKIP` actions, field-level diffs, cross-region warnings, and missing secrets before mutating anything:

```bash
aa-migrate plan \
  --bundle ./bundles/dev-en \
  --target-project my-staging-project \
  --target-location us \
  --map-file ./mapping-staging.json
```

Compare two live projects directly for configuration drift (exit code `2` if drift exists, `0` if clean):

```bash
aa-migrate diff \
  --source-project my-dev-project \
  --source-location us \
  --target-project my-staging-project \
  --target-location us
```

### 4. Import or Direct One-Shot Migration

Import a reviewed bundle and save the resulting `source -> target` resource ID map:

```bash
aa-migrate import \
  --bundle ./bundles/dev-en \
  --target-project my-staging-project \
  --target-location us \
  --map-file ./mapping-staging.json \
  --on-conflict update \
  --publish-workflows \
  --state-out ./id_map-staging.json
```

Or run a direct project-to-project migration (with `--dry-run` first):

```bash
aa-migrate migrate \
  --source-project my-dev-project \
  --source-location us \
  --target-project my-staging-project \
  --target-location us \
  --profile 12345678-abcd-efgh-ijkl-1234567890ab \
  --strict-refs \
  --preserve-target-fields notificationConfig.topic \
  --dry-run
```

#### Additional Promotion & Workflow Commands

- **Standalone selection & workflow views**: pass `--workflow`, `--companion-agent`, `--generator`, or `--tool` with `--workflow-version DRAFT|LIVE` on `export` / `migrate`.
- **Plan drift guard & collision naming**: save a plan via `aa-migrate plan ... --out plan.json` and enforce exact target parity with `aa-migrate import ... --plan-file plan.json`. Using `--on-conflict create-new` allocates `{id}-copy1`, `{id}-copy2`, ... on ID-preserving resources.
- **Structured Workflow JSON Schema, Validation & Batch Import**: see [docs/workflow-schema.md](docs/workflow-schema.md), validate JSON files via `aa-migrate workflow validate ./workflows/`, and batch-import with optional agent attachment via `aa-migrate workflow import-batch ./workflows/ --project my-staging-project --publish --companion-agent my-ca --yes`.
- **BPMN 2.0 XML Conversion**: deterministically convert legacy BPMN `.xml` flows into validated CA workflow JSON via `aa-migrate convert-bpmn ./bpmn/ --out ./workflows/ --project my-staging-project [--tool-map tool_map.json]`.

---

## Development & Tests

```bash
make test
make format
make lint
```

### Live GCP Integration Validation

To validate end-to-end against two live GCP projects (creates a synthetic Tool → Generator → Workflow → Companion Agent → Conversation Profile from scratch, exports, imports, verifies parity/updates, and tears down both projects):

```bash
AA_MIGRATE_SRC_PROJECT=my-dev-project \
AA_MIGRATE_DST_PROJECT=my-staging-project \
AA_MIGRATE_LOCATION=global \
make test-live
```

Optionally pass `AA_MIGRATE_EXISTING_PROFILE=<profile-id>` (and `AA_MIGRATE_MAP_FILE=./mapping.json`) to also test cloning an existing profile into the target project and tearing down the cloned resources afterward. Set `AA_MIGRATE_SKIP_TEARDOWN=1` to keep created resources in GCP for manual Console inspection instead of deleting them.
