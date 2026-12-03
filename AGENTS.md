# Agent Guide — Operating `agent-assist-migrator`

Use this guide when an AI coding or ops agent drives `agent-assist-migrator` on behalf of an engineer or solutions builder.

## Core Principles

1. **Deterministic CLI first**: Never hand-craft Dialogflow / CES REST calls or mutate target GCP projects directly. Run `agent-assist-migrator` for all reads, dependency resolution, reference rewrites, validation, and writes.
2. **Preview before mutate**: Always generate a plan (`--out plan.json` or `--dry-run`) and explain changes, external references, redacted secrets, and conflicts clearly before applying.
3. **Require explicit confirmation**: Obtain user approval for mutating writes (`import`, `migrate`, `workflow import-batch`, `rollback`) and resolve conflicts via `--decisions-file` or `mapping.json`.
4. **Keep secrets out of files**: Place credentials only in `${ENV_VAR}` references inside `mapping.json`, and never commit bundles containing sensitive configuration or customer data.

## Standard Cross-Project Promotion Loop

1. **Export**:
   ```bash
   agent-assist-migrator export --project <src> --location <loc> --profile <id-or-name> --include-ces-apps --out ./bundle
   ```
   *(Or target standalone resources with `--workflow`, `--companion-agent`, `--generator`, or `--tool`.)*

2. **Generate Environment Map (`mapping.json`)**:
   ```bash
   agent-assist-migrator init-map --bundle ./bundle --target-project <dst> --target-location <loc> --out ./mapping.json
   ```
   Help the user fill in target Pub/Sub topics, CES apps, external endpoints, and `${ENV_VAR}` secret overrides.

3. **Dry-Run Preview & Conflict Triage**:
   ```bash
   agent-assist-migrator plan --bundle ./bundle --target-project <dst> --map-file ./mapping.json --strict-refs --out ./plan.json --json
   ```
   Read `plan.json`:
   - Summarize `CREATE`, `UPDATE`, and `SKIP` actions and `changed_fields`.
   - Flag any `REDACTED_SECRET`, `UNMAPPED_EXTERNAL_REF`, `AMBIGUOUS_TARGET_MATCH`, or `CROSS_REGION_REF` warnings.
   - If the user wants custom handling per resource (`overwrite`, `reuse`, `create-new`, or `bind`), write a `decisions.json`:
     ```json
     {
       "projects/src/locations/global/conversationProfiles/abc": {
         "action": "bind",
         "target": "projects/dst/locations/global/conversationProfiles/xyz"
       }
     }
     ```

4. **Apply with Drift Guard & Incremental State**:
   ```bash
   agent-assist-migrator import \
     --bundle ./bundle \
     --target-project <dst> \
     --map-file ./mapping.json \
     --plan-file ./plan.json \
     --decisions-file ./decisions.json \
     --state-out ./state.json \
     --yes
   ```
   Note: Versioned workflows are only published if `--publish-workflows` is passed.

5. **Recover / Verify**:
   - Verify parity with `agent-assist-migrator diff --bundle ./bundle --target-project <dst> --map-file ./mapping.json`.
   - If an import failed partway through and needs cleanup, undo newly created resources (and optionally restore pre-patch snapshots) via:
     ```bash
     agent-assist-migrator rollback --state ./state.json --restore-updates
     ```

## BPMN Conversion & Bring-Your-Own-LLM Workflow

1. Discover recurring function tasks across XMLs:
   ```bash
   agent-assist-migrator convert-bpmn ./bpmn_dir --init-tool-map ./tool_map.json
   ```
2. Convert & unfurl subflows for Day-1 deployment (no runtime `NESTED_WORKFLOW` dependency):
   ```bash
   agent-assist-migrator convert-bpmn ./bpmn_dir --out ./wf_json --project <dst> --tool-map ./tool_map.json --inline-subflows
   ```
3. *(Optional AI enrichment)*: As the user's own LLM agent, review generated `./wf_json/*.json` files—reclassifying remaining `MANUAL_ACTION` steps, refining converted HTML bullet points into concise agent coaching prompts, and checking multi-action steps against [docs/workflow-schema.md](docs/workflow-schema.md)—then re-verify with:
   ```bash
   agent-assist-migrator workflow validate ./wf_json
   agent-assist-migrator workflow import-batch ./wf_json --project <dst> --publish --yes
   ```
