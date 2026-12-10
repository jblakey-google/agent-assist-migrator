# `agent-assist-migrator`

An open-source, IaC-style CLI for exporting, validating, diffing, planning, and promoting **Google Cloud Agent Assist** configurations (**Conversation Profiles**, **Companion Agents**, **Companion Agent Workflows**, **Generators**, **Tools**, **CES Apps**, and **Knowledge Bases**) across GCP projects and regions, plus converting legacy **BPMN 2.0 XML** call flows into validated Companion Agent Workflows.

Built as a deterministic, zero-dependency Python CLI running directly under the caller's GCP credentials (`dev → staging → prod`) until native Cloud Console cross-project promotion ships. See [AGENTS.md](AGENTS.md) if driving `agent-assist-migrator` with an AI coding agent.

---

## Supported Resources & Topological Import Order

`agent-assist-migrator` resolves the dependency graph of a `ConversationProfile` and imports resources in strict topological order:

1. **Knowledge Bases & Documents** (`projects/*/locations/*/knowledgeBases/*` + `/documents/*`)
2. **Dialogflow Tools** (`projects/*/locations/*/tools/*`, preserves `toolId` when `--preserve-ids` is enabled)
3. **CES Apps** *(optional via `--include-ces-apps`, `--add-missing-tools`)* (`ces.googleapis.com/v1beta` `exportApp` / `importApp` with embedded archive reference rewriting, `tools`/`toolsets` creation & `PATCH` sync, and preflight warnings for nested `AgentTool` / `OpenApiTool` / `ConnectorTool` definitions)
4. **Companion Agent Workflows** (`projects/*/locations/*/companionAgentWorkflows/*`, preserves `companionAgentWorkflowId`, topologically sorts & publishes `NESTED_WORKFLOW` children before parents, gracefully skipped with a warning if target returns `404 UNIMPLEMENTED`)
5. **Generators** (`projects/*/locations/*/generators/*`, preserves `generatorId`)
6. **Companion Agents** (`projects/*/locations/*/companionAgents/*`, preserves `companionAgentId`)
7. **Conversation Profiles** (`projects/*/locations/*/conversationProfiles/*`, matched by `displayName` or `mapping.json` since the API assigns new profile IDs on creation)

---

## Installation

Requires **Python 3.11+** and **Google Cloud SDK (`gcloud`)** (or `GOOGLE_OAUTH_ACCESS_TOKEN`). Zero third-party runtime dependencies. *(Also installs `aa-migrate` as a short alias.)*

```bash
# Run directly without cloning
uvx --from git+https://github.com/jblakey-google/agent-assist-migrator agent-assist-migrator --help

# Or install globally with uv
uv tool install git+https://github.com/jblakey-google/agent-assist-migrator

# Local checkout development
uv sync
uv run agent-assist-migrator --help
```

### Install as an AI Agent Skill (Jetski, Gemini, Claude Code, Codex, etc.)

The CLI bundles an agent-agnostic skill ([skills/agent-assist-migrator/SKILL.md](skills/agent-assist-migrator/SKILL.md)) you can install in one command without cloning:

```bash
# One-liner via uvx (installs into all detected agent skill directories)
uvx --from git+https://github.com/jblakey-google/agent-assist-migrator agent-assist-migrator install-skill

# Or target a specific agent / project-local skills folder (use --symlink from a local checkout)
agent-assist-migrator install-skill --jetski
agent-assist-migrator install-skill --claude
agent-assist-migrator install-skill --target ./.agents/skills

# Uninstall
agent-assist-migrator install-skill --uninstall --jetski
```

**Permissions**: Caller credentials require read access on the source project (`roles/dialogflow.reader`, `roles/ces.viewer` if exporting CES apps) and write access on the destination project (`roles/dialogflow.admin`, `roles/ces.admin`, and read/write on target Pub/Sub topics).

---

## Authentication

By default (`--auth-mode auto`), `agent-assist-migrator` checks:
1. `GOOGLE_OAUTH_ACCESS_TOKEN` or `GCP_ACCESS_TOKEN` environment variable
2. Application Default Credentials (`gcloud auth application-default print-access-token` — required for gated `v2beta1` endpoints like `companionAgentWorkflows`)
3. Standard gcloud user credentials (`gcloud auth print-access-token`)

Every request sends `x-goog-user-project` (defaults to the source/target project, override with `--quota-project`) and routes to the matching regional endpoint (`https://{location}-dialogflow.googleapis.com` or `https://dialogflow.googleapis.com` for `global`).

---

## End-to-End Use Case: Bilingual BPMN Call Flows → Multi-Env Agent Assist

For teams migrating legacy contact-center procedures into Agent Assist Companion Agents across `dev → staging → prod`:

1. **Discover recurring backend function calls across BPMN XMLs**:
   ```bash
   agent-assist-migrator convert-bpmn ./bpmn_exports --init-tool-map ./tool_map.json
   ```
   Map shared tasks once in `tool_map.json` to CES `SYSTEM_ACTION` specs (`ces_tool` / `ces_toolset`).
2. **Convert bilingual flows & inline subflows for Day-1 deployment**:
   ```bash
   agent-assist-migrator convert-bpmn ./bpmn_exports \
     --out ./workflows \
     --project my-dev-project \
     --lang both \
     --tool-map ./tool_map.json \
     --inline-subflows
   ```
   *(Optionally let an AI assistant refine remaining `MANUAL_ACTION` prose using [AGENTS.md](AGENTS.md), then verify with `agent-assist-migrator workflow validate ./workflows`.)*
3. **Import & publish workflows into `dev`**:
   ```bash
   agent-assist-migrator workflow import-batch ./workflows \
     --project my-dev-project \
     --companion-agent my-companion-agent \
     --publish \
     --yes
   ```
4. **Promote `dev → staging → prod`** using `export` → `init-map` → `plan --strict-refs` → `import --plan-file` → `diff` (and `rollback --restore-updates` if needed).

### Try the Included Samples (`examples/`)

The repository includes sanitized bilingual BPMN fixtures ([examples/bpmn-call-flows/](examples/bpmn-call-flows/)) and a starter environment map ([examples/cross-project-bundle/mapping.example.json](examples/cross-project-bundle/mapping.example.json)) you can run offline with zero GCP credentials:

```bash
# 1. Discover recurring tasks in the sample BPMN XMLs
agent-assist-migrator convert-bpmn examples/bpmn-call-flows \
  --init-tool-map /tmp/sample_tool_map.json

# 2. Convert both EN & FR workflows, map CES tools, and unfurl the payment subflow inline
agent-assist-migrator convert-bpmn examples/bpmn-call-flows \
  --out /tmp/sample_workflows \
  --project my-dev-project \
  --lang both \
  --tool-map examples/bpmn-call-flows/tool_map.json \
  --inline-subflows

# 3. Validate the generated CompanionAgentWorkflow JSON files
agent-assist-migrator workflow validate /tmp/sample_workflows
```

---

## Quickstart Workflows

### 1. Inspect or Export a Conversation Profile & All Dependencies

List existing profiles, Companion Agents, Workflows, Generators, Tools, Knowledge Bases, or CES apps in a project (`agent-assist-migrator list --project my-dev-project --location us`), then export a specific profile (by ID, full resource name, or `displayName`) and automatically crawl its dependencies into a Git-friendly directory bundle:

```bash
agent-assist-migrator export \
  --project my-dev-project \
  --location us \
  --profile 12345678-abcd-efgh-ijkl-1234567890ab \
  --out ./bundles/dev-en
```

Or export everything in a project/location to a single JSON file:

```bash
agent-assist-migrator export \
  --project my-dev-project \
  --location us \
  --all \
  --include-ces-apps \
  --out ./bundles/dev-us.json
```

### 2. Generate Environment Mapping Template (`mapping.json`)

Discover all external references (Pub/Sub topics, CES apps/tools, CX agents, Vertex AI Search DataStores, Service Directory services, redacted tool API keys) and emit a starter `mapping.json`:

```bash
agent-assist-migrator init-map \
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
agent-assist-migrator plan \
  --bundle ./bundles/dev-en \
  --target-project my-staging-project \
  --target-location us \
  --map-file ./mapping-staging.json
```

Compare two live projects directly for configuration drift (exit code `2` if drift exists, `0` if clean):

```bash
agent-assist-migrator diff \
  --source-project my-dev-project \
  --source-location us \
  --target-project my-staging-project \
  --target-location us
```

### 4. Import or Direct One-Shot Migration

Import a reviewed bundle and save the resulting `source -> target` resource ID map:

```bash
agent-assist-migrator import \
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
agent-assist-migrator migrate \
  --source-project my-dev-project \
  --source-location us \
  --target-project my-staging-project \
  --target-location us \
  --profile 12345678-abcd-efgh-ijkl-1234567890ab \
  --strict-refs \
  --preserve-target-fields notificationConfig.topic \
  --dry-run
```

#### Conflict Resolution, Recovery & Workflow Commands

- **Standalone selection & workflow views**: pass `--workflow`, `--companion-agent`, `--generator`, or `--tool` with `--workflow-version DRAFT|LIVE` on `export` / `migrate`.
- **Conflict policies & per-resource decisions**: default `--on-conflict update` overwrites matched resources in an IaC workflow (`--on-conflict skip` reuses existing targets; `--on-conflict create-new` allocates `{id}-copyN` or suffixed `displayName`s). Use `--interactive` or `--decisions-file decisions.json` (`overwrite`, `reuse`, `create-new`, `bind`) to resolve conflicts per resource, or `--ignore-conflicts` to auto-confirm and resolve ambiguous name matches.
- **Drift guard & crash-safe rollback**: save a plan via `agent-assist-migrator plan ... --out plan.json` and enforce bundle + target parity with `agent-assist-migrator import ... --plan-file plan.json`. State is flushed incrementally to `--state-out state.json`, allowing clean teardown of newly created resources (and `--restore-updates` pre-patch restoration of `UPDATE`d resources) via `agent-assist-migrator rollback --state state.json`.
- **Structured Workflow JSON Schema, Validation & Batch Import**: see [docs/workflow-schema.md](docs/workflow-schema.md), validate JSON files via `agent-assist-migrator workflow validate ./workflows/`, and batch-import with optional agent attachment via `agent-assist-migrator workflow import-batch ./workflows/ --project my-staging-project --publish --companion-agent my-ca --yes`.
- **BPMN 2.0 XML Conversion (`--inline-subflows` & BYO-LLM)**:
  - Discover recurring function tasks first: `agent-assist-migrator convert-bpmn ./bpmn/ --init-tool-map tool_map.json`
  - Convert & unfurl subflows inline for Day-1 deployment (no runtime `NESTED_WORKFLOW` dependency): `agent-assist-migrator convert-bpmn ./bpmn/ --out ./workflows/ --project my-staging-project --lang en --tool-map tool_map.json --inline-subflows` *(pass `--lang both` for EN+FR variants or any ISO language code)*.
  - Bring Your Own LLM: follow [AGENTS.md](AGENTS.md) to optionally refine unmapped `MANUAL_ACTION` steps and slide prose using any AI coding assistant before `workflow validate` + `workflow import-batch`.

---

## Known Limitations

- **Non-atomic across stores**: Dialogflow `ConversationProfile`, Agent Assist resources (`CompanionAgent`/`Workflow`/`Generator`/`Tool`), and CX Agent Studio (`CES`) live in separate storage systems; client-side writes execute sequentially in dependency order (`rollback --state` recovers partial `CREATE`s, and `--restore-updates` restores recorded `UPDATE` snapshots).
- **Private GCS objects & IAM**: Knowledge Base `Document` definitions are synced and overwritten on update, and `SOURCE_GCS_URI` preflight warnings emit a ready-to-run `gcloud storage cp` snippet when `contentUri` still points to the source project; executing the object copy and granting target service-agent bucket permissions remain the caller's responsibility.
- **Gated `v2beta1` workflow visibility**: Some environments hide `companionAgentWorkflows` (`404 UNIMPLEMENTED`) or strip `NESTED_WORKFLOW` fields without allowlisting (`--inline-subflows` avoids runtime nesting on Day 1).
- **Versioning**: Versioned workflows are only published when `--publish-workflows` / `--publish` is passed explicitly.

---

## Development & Tests

```bash
make test
make format
make lint
```

### Live GCP Integration Validation

To validate end-to-end against two live GCP projects (creates a synthetic CES App/Tool → Tool → Generator → Workflow → Companion Agent → Conversation Profile from scratch, runs export/import/diff/update roundtrips plus live `convert-bpmn --inline-subflows` `SYSTEM_ACTION` publishing, and tears down both projects):

```bash
AA_MIGRATE_SRC_PROJECT=my-dev-project \
AA_MIGRATE_DST_PROJECT=my-staging-project \
AA_MIGRATE_LOCATION=global \
make test-live
```

Optionally, pass `AA_MIGRATE_EXISTING_PROFILE=<profile-id>` (and `AA_MIGRATE_MAP_FILE=./mapping.json`) to also test cloning an existing profile into the target project and tearing down the cloned resources afterward. Set `AA_MIGRATE_SKIP_TEARDOWN=1` to keep created resources in GCP for manual Console inspection instead of deleting them.

To run live integration tests in GitHub Actions (via [.github/workflows/integration.yml](.github/workflows/integration.yml)), bootstrap Workload Identity Federation and repository secrets/variables with [scripts/setup-github-wif.sh](scripts/setup-github-wif.sh):

```bash
./scripts/setup-github-wif.sh \
  --src-project my-dev-project \
  --dst-project my-staging-project
```
