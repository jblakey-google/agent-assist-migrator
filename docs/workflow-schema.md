# Companion Agent Workflow JSON Schema Reference

This document describes the structured JSON contract for Dialogflow `CompanionAgentWorkflow` (`v2beta1`) resources supported by `agent-assist-migrator workflow validate` and `agent-assist-migrator workflow import-batch`.

> [!NOTE]
> Both camelCase (`displayName`, `rootStepId`, `targetStepId`) and proto snake_case (`display_name`, `root_step_id`, `target_step_id`) keys are accepted by `v2beta1` JSON endpoints and `agent-assist-migrator workflow validate`. CamelCase is canonical for REST responses.

## 1. Top-Level Fields

| Field | Type | Required | Constraints / Notes |
| --- | --- | --- | --- |
| `displayName` | string | Yes | Max **63 characters**. Shown in Agent Assist Console. |
| `description` | string | Recommended | Used by the runtime router to match customer intent to this workflow. |
| `rootStepId` | string | Recommended | ID of entry step. If omitted, defaults to `steps[0].id`. Must not contain `/`. |
| `steps` | `Step[]` | Yes | Must form a connected DAG reachable from `rootStepId` (no cycles, no orphan steps). |
| `name` | string | No | Optional source resource name (`projects/{p}/locations/{l}/companionAgentWorkflows/{id}`). Trailing `{id}` is preserved on creation unless `--no-preserve-ids`. |

Runtime platform limits:
- Up to **20 live workflows** attached per `CompanionAgent`.
- **Single-level nesting** only: a `NESTED_WORKFLOW` child workflow cannot contain `NESTED_WORKFLOW` steps.
- **Child-first publishing**: child workflows must be published live (`mark_live=true`) before a parent referencing them can be published live.

## 2. Variables & Typed Schema

Every variable declared in `informationCollectionAction.variables`, `manualExternalSystemAction.variables`, or `systemAction.outputVariableMappings[].variable` must:
- Have a non-empty `name` containing **no `/`** (reserved for nested workflow expansion).
- Specify **exactly one** `variableType` oneof key:
  - `"stringType": {}`
  - `"numberType": {}`
  - `"booleanType": {}`
  - `"enumType": {"values": ["OPT_A", "OPT_B"]}`

## 3. Step Types & Canonical Examples

Keep **1 action per step** (`actions` has length 1 for active steps; 0 for `NESTED_WORKFLOW` and `END_WORKFLOW`), and place agent-facing guidance in `messageSuggestionConfig.content` or `displayDetails.content`.

### `INFORMATIONAL_MESSAGE`
Completes when the human agent communicates the guidance.

```json
{
  "id": "step_greeting",
  "type": "INFORMATIONAL_MESSAGE",
  "title": "Share Policy Overview",
  "actions": [
    {
      "humanAgentAction": {
        "informationalResponseAction": {
          "messageSuggestionConfig": {
            "content": "Explain the standard 30-day return window to the customer.",
            "verbatim": false
          }
        }
      }
    }
  ],
  "transitions": [{"targetStepId": "step_collect_order"}]
}
```

### `INFORMATION_COLLECTION`
Collects one or more typed variables from the conversation.

```json
{
  "id": "step_collect_order",
  "type": "INFORMATION_COLLECTION",
  "title": "Collect Order ID",
  "actions": [
    {
      "humanAgentAction": {
        "informationCollectionAction": {
          "variables": [
            {
              "name": "order_id",
              "description": "8-digit order reference ID.",
              "stringType": {}
            }
          ],
          "messageSuggestionConfig": {
            "content": "Ask the customer for their order ID."
          }
        }
      }
    }
  ],
  "transitions": [{"targetStepId": "step_lookup_order"}]
}
```

### `SYSTEM_ACTION`
Invokes a CES Tool or Toolset and maps outputs into workflow variables.

```json
{
  "id": "step_lookup_order",
  "type": "SYSTEM_ACTION",
  "title": "Lookup Order",
  "actions": [
    {
      "systemAction": {
        "cesToolSpec": {
          "cesTool": "projects/PROJECT_ID/locations/us/apps/APP_ID/tools/TOOL_ID",
          "confirmationRequirement": "NOT_REQUIRED",
          "proactiveEnabled": true,
          "reactiveEnabled": false
        },
        "displayDetails": {
          "content": "Look up the order status in the backend CRM."
        },
        "outputVariableMappings": [
          {
            "variable": {
              "name": "order_status",
              "description": "Current fulfillment status.",
              "stringType": {}
            },
            "fieldPaths": [{"path": "status"}]
          }
        ]
      }
    }
  ],
  "transitions": [
    {
      "targetStepId": "step_manual_refund",
      "condition": {"variableCondition": "order_status = 'ELIGIBLE'"}
    },
    {
      "targetStepId": "step_done"
    }
  ]
}
```

### `MANUAL_ACTION`
Instructs the human agent to perform an action in an external UI.

```json
{
  "id": "step_manual_refund",
  "type": "MANUAL_ACTION",
  "title": "Process Refund in Portal",
  "actions": [
    {
      "humanAgentAction": {
        "manualExternalSystemAction": {
          "displayDetails": {
            "content": "Open the Billing Portal and submit a full refund for this order."
          }
        }
      }
    }
  ],
  "transitions": [{"targetStepId": "step_done"}]
}
```

### `NESTED_WORKFLOW`
Delegates to another published workflow (`actions` must be empty).

```json
{
  "id": "step_wrapup",
  "type": "NESTED_WORKFLOW",
  "title": "Run Standard Wrap-Up",
  "nestedWorkflow": {
    "companionAgentWorkflow": "projects/PROJECT_ID/locations/global/companionAgentWorkflows/wrapup-subflow"
  },
  "transitions": [{"targetStepId": "step_done"}]
}
```

### `END_WORKFLOW`
Terminal step (`actions` and `transitions` must both be empty).

```json
{
  "id": "step_done",
  "type": "END_WORKFLOW",
  "title": "Complete Workflow"
}
```

## 4. Transition Condition Rules

- Each step may have **at most one** unconditional fallback transition (omitted `condition`).
- Console-compatible `variableCondition` expressions support up to **3 clauses** joined by `AND` or `OR` (or `&&` / `||`), without grouping parentheses `()` (balanced `(...)` grouping is supported by the backend parser and flagged as a Console-compatibility warning), and without infix word operators (`contains`, `startswith`, `endswith`, `in`, `like`, `matches`, `is`).
- String method predicates `var.contains('...')`, `var.startsWith('...')`, and `var.endsWith('...')` are supported on `stringType` variables.
- Numeric comparisons (`>`, `>=`, `<`, `<=`) are supported on `numberType` variables; `=` / `!=` (and `==` in API payloads) work across variable types.
- Plain English conditions without operator characters (`=`, `<`, `>`) or forbidden word operators are also placed in `variableCondition` for LLM-evaluated branching.
