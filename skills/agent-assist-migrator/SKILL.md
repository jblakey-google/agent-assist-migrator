---
name: agent-assist-migrator
description: >-
  Deterministic CLI workflow for exporting, diffing, planning, promoting, and
  rolling back Google Cloud Agent Assist configurations (Conversation Profiles,
  Companion Agents, Workflows, Generators, Tools, CES Apps, and Knowledge
  Bases) across GCP projects and regions, converting legacy BPMN 2.0 XML call
  flows into validated Companion Agent Workflows, and migrating legacy AI Coach
  generators into Companion Agents. Use when promoting Agent Assist configs
  across environments, comparing live projects or Git snapshots, converting
  BPMN XMLs to workflows, or migrating AI Coach to Companion Agents. Don't use
  for hand-crafting raw Dialogflow or CES REST API calls directly.
---

# Agent Assist Migrator Skill

Operate `agent-assist-migrator` (`aa-migrate`) deterministically for all Google
Cloud Agent Assist reads, dependency resolution, reference rewrites, validation,
and writes. Never hand-craft raw Dialogflow or CES REST payloads when the CLI
supports the operation.

## Prerequisites

Verify the CLI is installed (or run directly with `uvx`):

```bash
agent-assist-migrator --help
# Or without a global install:
uvx --from git+https://github.com/jblakey-google/agent-assist-migrator agent-assist-migrator --help
```

## Non-Negotiable Safety Rules

1. **Preview before every write:** Always run `plan` (or `--dry-run`) and show
   the full `CREATE` / `UPDATE` / `SKIP` summary, `changed_fields`, and
   preflight warnings (`UNPUBLISHED_WORKFLOW_DRAFT`, `REDACTED_SECRET`,
   `UNMAPPED_EXTERNAL_REF`, `AMBIGUOUS_TARGET_MATCH`, `CROSS_REGION_REF`) to
   the human user before mutating GCP.
2. **Explicit human approval:** Never run mutating `import`, `migrate`,
   `workflow import-batch`, or `rollback` without explicit user approval of
   that exact plan in the current turn.
3. **Respect read-only guards:** Never unset or bypass `AA_MIGRATE_READONLY`.
4. **Keep secrets out of files:** Place credentials only in `${ENV_VAR}`
   placeholders inside `mapping.json`; never commit secrets or customer data.

---

## Workflow 1: Cross-Project Promotion (`dev → staging → prod`)

1. **Export** a profile (or standalone `--workflow`, `--companion-agent`,
   `--generator`, `--tool`) and its dependency graph:
   ```bash
   agent-assist-migrator export \
     --project <src> --location <loc> \
     --profile <id-or-name> --include-ces-apps \
     --out ./bundle
   ```
2. **Generate environment map (`mapping.json`):**
   ```bash
   agent-assist-migrator init-map \
     --bundle ./bundle --target-project <dst> --target-location <loc> \
     --out ./mapping.json
   ```
   Fill in target Pub/Sub topics, CES apps, external endpoints, and `${ENV_VAR}`
   secret overrides with the user.
3. **Dry-run plan & conflict triage:**
   ```bash
   agent-assist-migrator plan \
     --bundle ./bundle --target-project <dst> --target-location <loc> \
     --map-file ./mapping.json --strict-refs \
     --out ./plan.json --json
   ```
   Present the plan, `changed_fields`, and warnings. If per-resource conflict
   overrides are needed (`overwrite`, `reuse`, `create-new`, `bind`), write a
   `decisions.json` and re-plan.
4. **Apply after explicit approval** (with drift guard + rollback state):
   ```bash
   agent-assist-migrator import \
     --bundle ./bundle --target-project <dst> --target-location <loc> \
     --map-file ./mapping.json --plan-file ./plan.json \
     --state-out ./state.json --publish-workflows --yes
   ```
5. **Verify or roll back:**
   - Parity check: `agent-assist-migrator diff --bundle ./bundle --target-project <dst> --map-file ./mapping.json`
   - Historical Git diff/rollback: pass `--bundle git:<ref>[:<subpath>]` (e.g. `git:HEAD~1:bundles/prod`) to `diff`, `plan`, or `import`.
   - Undo partial or unwanted writes: `agent-assist-migrator rollback --state ./state.json --restore-updates`

---

## Workflow 2: BPMN 2.0 XML → Companion Agent Workflows (2-Stage)

### Stage 1: Deterministic Conversion
1. **Discover recurring tasks and boilerplate:**
   ```bash
   agent-assist-migrator convert-bpmn ./bpmn_dir --init-tool-map ./tool_map.json
   ```
   Map backend tasks to CES tools (`ces_tool` or `ces_toolset` + `operation_id`)
   and mark technical boilerplate with `"action": "drop"`.
2. **Convert XMLs:**
   - **Default (recommended for allowlisted projects):** emits depth-1
     `NESTED_WORKFLOW` references (`nestedWorkflow.companionAgentWorkflow`) so
     shared subflows stay modular and don't consume the 20-workflow-per-agent
     cap.
   - **Inline mode (`--inline-subflows`):** unfurls small subflows within
     `--max-inline-steps` (default `20`) and `--max-workflow-steps` (default
     `80`).
   ```bash
   agent-assist-migrator convert-bpmn ./bpmn_dir \
     --out ./workflows --project <dst> --location <loc> \
     --lang en --tool-map ./tool_map.json
   ```

### Stage 2: Human-in-the-Loop Gap Resolution & Verification
3. **Read `./workflows/conversion_report.json`** and resolve `gaps[]` with the
   user before importing:
   - `cycle_edge_removed` *(blocking)*: CompanionAgent workflows must be strict
     DAGs. Ask the business owner whether to fold retries into a single step's
     prompt, unroll a bounded number of attempts (with an explicit exhaustion
     path), or end cleanly and let CompanionAgent re-trigger.
   - `unsupported_gateway` *(blocking)*: Sequence async API callouts as trigger
     + check-result steps.
   - `complex_condition` / `ambiguous_chained_default` *(blocking)*: Replace
     `[UNRESOLVED]` sentinels with valid `variableCondition` expressions.
   - `subflow_over_budget` / `workflow_step_budget_exceeded` /
     `shared_subflow_not_duplicated`: Map large/shared subflows to CXAS
     Specialist `AgentTool`s or depth-1 `NESTED_WORKFLOW`s.
   - `agent_context_condition`: Conditions testing agent/team attributes
     (`agentSegment`, etc.) cannot be collected from callers; split workflows
     per team, inject via conversation context, or add an explicit step.
   - `intranet_url_in_customer_text`: Move internal agent links out of
     `messageSuggestionConfig.content` into `MANUAL_ACTION` `displayDetails`.
   - `branching_unmapped_function`: Convert to `INFORMATION_COLLECTION` or map
     to a `SYSTEM_ACTION` (`ManualAction.variables` is ignored at runtime).
4. **Deterministic verification & schema validation:**
   ```bash
   agent-assist-migrator convert-bpmn ./bpmn_dir --verify ./workflows
   agent-assist-migrator workflow validate ./workflows
   ```
5. **Dry-run & approved batch import** (attaches only top-level workflows to
   `--companion-agent` by default, skipping nested child workflows):
   ```bash
   agent-assist-migrator workflow import-batch ./workflows \
     --project <dst> --location <loc> --publish \
     --companion-agent <agent-id> --dry-run
   # After explicit user approval, rerun with --yes instead of --dry-run.
   ```

---

## Workflow 3: Legacy AI Coach → Companion Agent Migration

```bash
agent-assist-migrator migrate-ai-coach ./bundle \
  --out ./migrated_agent --project <dst> --location <loc> \
  --ces-app projects/<dst>/locations/us/apps/<app-id>
```

Inspect `./migrated_agent/ai_coach_migration_report.json` with the user:
- Review `WORKFLOW_CANDIDATE` warnings (`TOOL_CALL_COMPLETION` chains).
- Review `PROACTIVE_ONLY_TOOL_IN_MANUAL_CALL` warnings (`clientFunction` tools
  cannot use `reactiveEnabled: true`).
- Review any CompanionAgent hygiene warnings (`MISSING_NON_SUPPORT_SUPPRESSION`,
  `BROAD_GUIDANCE_CONDITION`).
