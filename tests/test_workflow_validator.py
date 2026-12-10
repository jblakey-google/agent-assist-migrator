"""Tests for CompanionAgentWorkflow schema/DAG validation and batch CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from agent_assist_migrator.cli import main
from agent_assist_migrator.client import DialogflowRestClient
from agent_assist_migrator.workflow_validator import (
    validate_companion_agent,
    validate_workflow,
    validate_workflow_batch,
)

if TYPE_CHECKING:
    from conftest import FakeCloudStore


def _valid_workflow(name: str = "") -> dict:
    wf = {
        "displayName":
            "Valid Sample Flow",
        "description":
            "Assist customer with order status check.",
        "rootStepId":
            "collect_id",
        "steps": [
            {
                "id": "collect_id",
                "type": "INFORMATION_COLLECTION",
                "actions": [{
                    "humanAgentAction": {
                        "informationCollectionAction": {
                            "variables": [{
                                "name": "order_id",
                                "description": "Order ID",
                                "stringType": {},
                            }],
                            "messageSuggestionConfig": {
                                "content": "Ask for order ID."
                            },
                        }
                    }
                }],
                "transitions": [{
                    "targetStepId": "check_status"
                }],
            },
            {
                "id": "check_status",
                "type": "MANUAL_ACTION",
                "actions": [{
                    "humanAgentAction": {
                        "manualExternalSystemAction": {
                            "displayDetails": {
                                "content": "Check status in CRM."
                            }
                        }
                    }
                }],
                "transitions": [{
                    "targetStepId": "done"
                }],
            },
            {
                "id": "done",
                "type": "END_WORKFLOW"
            },
        ],
    }
    if name:
        wf["name"] = name
    return wf


def test_validate_valid_workflow_has_no_issues() -> None:
    report = validate_workflow(_valid_workflow())
    assert report.is_valid
    assert not report.issues


def test_validate_rejects_cycles_orphans_slashes_and_long_names() -> None:
    bad = {
        "displayName":
            "X" * 64,
        "rootStepId":
            "s1",
        "steps": [
            {
                "id":
                    "s1",
                "type":
                    "INFORMATION_COLLECTION",
                "actions": [{
                    "humanAgentAction": {
                        "informationCollectionAction": {
                            "variables": [{
                                "name": "bad/var",
                                "stringType": {},
                                "numberType": {},
                            }],
                            "messageSuggestionConfig": {
                                "content": "Ask"
                            },
                        }
                    }
                }],
                "transitions": [
                    {
                        "targetStepId": "s2",
                        "condition": {
                            "variableCondition": "bad contains 'foo'"
                        },
                    },
                    {
                        "targetStepId": "s2"
                    },
                    {
                        "targetStepId": "s2"
                    },
                ],
            },
            {
                "id": "s2",
                "type": "END_WORKFLOW",
                "actions": [{
                    "title": "illegal"
                }],
                "transitions": [{
                    "targetStepId": "s1"
                }],
            },
            {
                "id": "orphan_step",
                "type": "END_WORKFLOW"
            },
        ],
    }
    report = validate_workflow(bad)
    assert not report.is_valid
    codes = {i.code for i in report.errors}
    assert {
        "DISPLAY_NAME_TOO_LONG",
        "SLASH_IN_VARIABLE_NAME",
        "INVALID_VARIABLE_TYPE",
        "FORBIDDEN_CONDITION_OPERATOR",
        "MULTIPLE_DEFAULT_TRANSITIONS",
        "DISALLOWED_ACTIONS",
        "TRANSITIONS_ON_END_STEP",
        "CYCLE_DETECTED",
        "ORPHAN_STEP",
    }.issubset(codes)


def test_validate_batch_multi_level_nesting_and_cap() -> None:
    grandchild = _valid_workflow(
        "projects/p/locations/global/companionAgentWorkflows/wf-grandchild")
    child = {
        "name":
            "projects/p/locations/global/companionAgentWorkflows/wf-child",
        "displayName":
            "Child",
        "rootStepId":
            "call_gc",
        "steps": [
            {
                "id": "call_gc",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "companionAgentWorkflow": grandchild["name"]
                },
                "transitions": [{
                    "targetStepId": "done"
                }],
            },
            {
                "id": "done",
                "type": "END_WORKFLOW"
            },
        ],
    }
    parent = {
        "name":
            "projects/p/locations/global/companionAgentWorkflows/wf-parent",
        "displayName":
            "Parent",
        "rootStepId":
            "call_c",
        "steps": [
            {
                "id": "call_c",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "companionAgentWorkflow": child["name"]
                },
                "transitions": [{
                    "targetStepId": "done"
                }],
            },
            {
                "id": "done",
                "type": "END_WORKFLOW"
            },
        ],
    }
    report = validate_workflow_batch([parent, child, grandchild])
    assert any(i.code == "MULTI_LEVEL_NESTING" for i in report.errors)

    many = [_valid_workflow() for _ in range(21)]
    cap_report = validate_workflow_batch(many)
    assert cap_report.is_valid
    assert any(i.code == "WORKFLOW_CAP_EXCEEDED" for i in cap_report.warnings)


def test_cli_workflow_validate_and_import_batch(
    fake_store: FakeCloudStore,
    tmp_path: Path,
) -> None:
    fake_store.workflows_allowlisted_projects.add("dev-proj")
    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    child_file = wf_dir / "child.json"
    parent_file = wf_dir / "parent.json"

    child_wf = _valid_workflow(
        "projects/src/locations/us/companionAgentWorkflows/wf-sub")
    parent_wf = {
        "name":
            "projects/src/locations/us/companionAgentWorkflows/wf-main",
        "displayName":
            "Main Flow",
        "rootStepId":
            "call_sub",
        "steps": [
            {
                "id": "call_sub",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "companionAgentWorkflow":
                        "projects/src/locations/us/companionAgentWorkflows/wf-sub"
                },
                "transitions": [{
                    "targetStepId": "done"
                }],
            },
            {
                "id": "done",
                "type": "END_WORKFLOW"
            },
        ],
    }
    child_file.write_text(json.dumps(child_wf), encoding="utf-8")
    parent_file.write_text(json.dumps(parent_wf), encoding="utf-8")

    assert main(["workflow", "validate", str(wf_dir)]) == 0

    def builder(
        project_id: str,
        location: str,
        auth_mode: str = "auto",
        quota_project: str | None = None,
    ) -> DialogflowRestClient:
        del auth_mode, quota_project
        return DialogflowRestClient(
            project_id=project_id,
            location=location,
            access_token="fake-token",
            opener=fake_store.opener,
        )

    assert (main(
        [
            "workflow",
            "import-batch",
            str(wf_dir),
            "--project",
            "dev-proj",
            "--location",
            "us",
            "--publish",
            "--companion-agent",
            "ca-sample-en",
            "--yes",
        ],
        client_builder=builder,
    ) == 0)

    expected_child = (
        "projects/dev-proj/locations/us/companionAgentWorkflows/wf-sub")
    expected_parent = (
        "projects/dev-proj/locations/us/companionAgentWorkflows/wf-main")
    assert fake_store.published_workflows == [expected_child, expected_parent]
    ca = fake_store.resources[
        "projects/dev-proj/locations/us/companionAgents/ca-sample-en"]
    attached = [s["workflow"] for s in ca["companionAgentWorkflowSpecs"]]
    # Nested child workflow should NOT be independently attached by default
    assert expected_child not in attached
    assert expected_parent in attached
    for spec in ca["companionAgentWorkflowSpecs"]:
        if spec["workflow"] == expected_parent:
            assert spec["proactiveEnabled"] is True
            assert spec["reactiveEnabled"] is False


def test_validate_string_method_conditions_grouping_and_empty_tool_spec(
) -> None:
    wf = _valid_workflow()
    wf["steps"][0]["transitions"] = [
        {
            "targetStepId": "check_status",
            "condition": {
                "variableCondition":
                    "order_id.startsWith('ORD') AND order_id.contains('42')"
            },
        },
        {
            "targetStepId": "done",
            "condition": {
                "variableCondition": "order_id.endsWith('99')"
            },
        },
    ]
    report = validate_workflow(wf)
    assert report.is_valid
    assert not report.issues

    # Grouping parentheses warn for Console compatibility without failing.
    wf["steps"][0]["transitions"][0]["condition"]["variableCondition"] = (
        "(order_id = '1' OR order_id.contains('42'))")
    grouped = validate_workflow(wf)
    assert grouped.is_valid
    assert {i.code for i in grouped.warnings} == {"PARENS_IN_CONDITION"}

    # Unbalanced parens fail closed; empty cesToolSpec warns.
    wf["steps"][0]["transitions"][0]["condition"]["variableCondition"] = (
        "(order_id = '1'")
    wf["steps"].insert(
        2,
        {
            "id": "call_api",
            "type": "SYSTEM_ACTION",
            "actions": [{
                "systemAction": {
                    "cesToolSpec": {
                        "cesTool": ""
                    },
                    "displayDetails": {
                        "content": "Call API"
                    },
                }
            }],
            "transitions": [{
                "targetStepId": "done"
            }],
        },
    )
    wf["steps"][1]["transitions"] = [{"targetStepId": "call_api"}]
    bad_report = validate_workflow(wf)
    assert not bad_report.is_valid
    assert "UNBALANCED_CONDITION_PARENS" in {i.code for i in bad_report.errors}
    assert "MISSING_CES_TOOL_BINDING" in {i.code for i in bad_report.warnings}


def test_validate_best_practices_warnings_and_companion_agent() -> None:
    wf = {
        "displayName":
            "BP Audit Workflow",
        "rootStepId":
            "step_api",
        "steps": [
            {
                "id":
                    "step_api",
                "type":
                    "SYSTEM_ACTION",
                "actions": [{
                    "systemAction": {
                        "cesToolSpec": {
                            "cesTool":
                                "projects/p/locations/us/apps/a/tools/t1",
                            "proactiveEnabled":
                                True,
                        },
                        "displayDetails": {
                            "content": "Lookup account."
                        },
                    }
                }],
                "transitions": [
                    {
                        "targetStepId": "step_ask",
                        "condition": {
                            "variableCondition": "validated"
                        },
                    },
                    {
                        "targetStepId": "end",
                        "condition": {
                            "variableCondition": "seasonBegun = true"
                        },
                    },
                ],
            },
            {
                "id": "step_ask",
                "type": "INFORMATION_COLLECTION",
                "actions": [{
                    "humanAgentAction": {
                        "informationCollectionAction": {
                            "variables": [{
                                "name": "choice",
                                "description": "Customer selection",
                                "enumType": {
                                    "values": ["yes", "no"]
                                },
                            }],
                            "messageSuggestionConfig": {
                                "content": "Ask customer."
                            },
                        }
                    }
                }],
                "transitions": [{
                    "targetStepId": "end"
                }],
            },
            {
                "id": "end",
                "type": "END_WORKFLOW"
            },
        ],
    }
    report = validate_workflow(wf)
    assert report.is_valid
    warn_codes = {w.code for w in report.warnings}
    assert {
        "PROACTIVE_WORKFLOW_TOOL",
        "BARE_BOOLEAN_CONDITION",
        "UNDECLARED_TRANSITION_VARIABLE",
        "ENUM_VALUES_NOT_IN_DESCRIPTION",
        "MISSING_SYSTEM_ACTION_FALLBACK",
    }.issubset(warn_codes)

    bad_ca = {
        "displayName":
            "Migrated CA",
        "overarchingGuidance":
            "You are an AI Co-Pilot.",
        "cesToolSpecs": [{
            "cesTool": "projects/p/locations/us/apps/a/tools/t1",
            "proactiveEnabled": True,
        }],
        "companionAgentWorkflowSpecs": [{
            "workflow":
                "projects/p/locations/global/companionAgentWorkflows/wf1",
            "proactiveEnabled":
                True,
            "reactiveEnabled":
                True,
        }],
        "guidanceInstructions": [{
            "displayName": "Dead Air Check",
            "condition": "After human agent has spoken at least once",
        }],
    }
    ca_report = validate_companion_agent(bad_ca, workflows=[wf])
    assert {w.code for w in ca_report.warnings} == {
        "PROACTIVE_WORKFLOW_TOOL",
        "REACTIVE_WORKFLOW_SPEC",
        "MISSING_NON_SUPPORT_SUPPRESSION",
        "BROAD_GUIDANCE_CONDITION",
    }

    clean_ca = {
        "displayName":
            "Migrated CA",
        "overarchingGuidance":
            "Keep replies concise. Do not trigger on greetings or goodbyes.",
        "cesToolSpecs": [{
            "cesTool": "projects/p/locations/us/apps/a/tools/t1",
            "proactiveEnabled": False,
            "reactiveEnabled": True,
        }],
        "companionAgentWorkflowSpecs": [{
            "workflow":
                "projects/p/locations/global/companionAgentWorkflows/wf1",
            "proactiveEnabled":
                True,
            "reactiveEnabled":
                False,
        }],
        "guidanceInstructions": [{
            "displayName":
                "Dead Air Check",
            "condition":
                "During prolonged silence (>=30s), never on greetings or goodbyes",
        }],
    }
    assert not validate_companion_agent(clean_ca, workflows=[wf]).issues


def test_validate_hardened_graph_condition_toolset_and_agent_rules() -> None:
    bad_wf = {
        "displayName":
            "Hardened Checks",
        "rootStepId":
            "__END__",
        "steps": [
            {
                "id":
                    "__END__",
                "type":
                    "INFORMATION_COLLECTION",
                "actions": [{
                    "humanAgentAction": {
                        "informationCollectionAction": {
                            "variables": [{
                                "name": "is_vip",
                                "description": "VIP flag",
                                "booleanType": {},
                            }],
                            "messageSuggestionConfig": {
                                "content": "Are you VIP?"
                            },
                        }
                    }
                }],
                "transitions": [
                    {
                        "targetStepId": "s_bad_type",
                        "condition": {
                            "variableCondition": "!is_vip"
                        },
                    },
                    {
                        "targetStepId": "s_mismatch",
                        "condition": {
                            "variableCondition": "is_vip != null"
                        },
                    },
                    {
                        "targetStepId": "s_toolset",
                        "condition": {
                            "variableCondition": "is_vip = 'y'"
                        },
                    },
                ],
            },
            {
                "id": "s_bad_type",
                "actions": [{
                    "humanAgentAction": {
                        "informationalResponseAction": {
                            "messageSuggestionConfig": {
                                "content": "Missing type"
                            }
                        }
                    }
                }],
                "transitions": [{
                    "targetStepId": "done"
                }],
            },
            {
                "id": "s_mismatch",
                "type": "INFORMATIONAL_MESSAGE",
                "actions": [{
                    "humanAgentAction": {
                        "manualExternalSystemAction": {
                            "displayDetails": {
                                "content": "Wrong action kind"
                            }
                        }
                    }
                }],
                "transitions": [{
                    "targetStepId": "done"
                }],
            },
            {
                "id": "s_toolset",
                "type": "SYSTEM_ACTION",
                "actions": [{
                    "systemAction": {
                        "toolsetTool": {
                            "toolset":
                                "projects/p/locations/us/apps/a/toolsets/ts",
                            "toolId":
                                "old_invalid_field",
                        },
                        "displayDetails": {
                            "content": "Run toolset"
                        },
                    }
                }],
                "transitions": [{
                    "targetStepId": "done"
                }],
            },
            {
                "id": "done",
                "type": "END_WORKFLOW"
            },
        ],
    }
    report = validate_workflow(bad_wf)
    err_codes = {e.code for e in report.errors}
    assert {
        "RESERVED_STEP_ID",
        "MISSING_STEP_TYPE",
        "ACTION_TYPE_MISMATCH",
        "UNSUPPORTED_NEGATION_SYNTAX",
        "NULL_COMPARISON_NOT_SUPPORTED",
        "BOOLEAN_LITERAL_MISMATCH",
        "INVALID_TOOLSET_FIELD",
    }.issubset(err_codes)

    ca_over_cap = {
        "displayName":
            "Over Cap Agent",
        "overarchingGuidance":
            "Do not trigger on greetings or goodbyes.",
        "companionAgentWorkflowSpecs": [{
            "workflow":
                f"projects/p/locations/global/companionAgentWorkflows/wf_{i}",
            "proactiveEnabled":
                i != 0,
            "reactiveEnabled":
                False,
        } for i in range(21)] + [{
            "workflow":
                "projects/p/locations/global/companionAgentWorkflows/wf_1",
            "proactiveEnabled":
                True,
            "reactiveEnabled":
                False,
        }],
    }
    ca_report = validate_companion_agent(ca_over_cap)
    assert {e.code for e in ca_report.errors} == {
        "WORKFLOW_CAP_EXCEEDED",
        "DUPLICATE_WORKFLOW_SPEC",
    }
    assert "WORKFLOW_NOT_PROACTIVE" in {w.code for w in ca_report.warnings}


def test_validate_nested_workflow_proto_and_child_constraints(
    monkeypatch,
    tmp_path: Path,
) -> None:
    empty_child = {
        "name": "projects/p/locations/us/companionAgentWorkflows/wf-empty",
        "displayName": "Empty Child",
        "rootStepId": "end",
        "steps": [{
            "id": "end",
            "type": "END_WORKFLOW"
        }],
    }
    bad_parent = {
        "name":
            "projects/p/locations/us/companionAgentWorkflows/wf-parent",
        "displayName":
            "Bad Nested Parent",
        "rootStepId":
            "s_legacy",
        "steps": [
            {
                "id": "s_legacy",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "workflow":
                        "projects/p/locations/eu/companionAgentWorkflows/wf-eu"
                },
                "transitions": [{
                    "targetStepId": "s_non_nested"
                }],
            },
            {
                "id": "s_non_nested",
                "type": "INFORMATIONAL_MESSAGE",
                "nestedWorkflow": {
                    "companionAgentWorkflow": empty_child["name"]
                },
                "actions": [{
                    "humanAgentAction": {
                        "informationalResponseAction": {
                            "messageSuggestionConfig": {
                                "content": "Hello"
                            }
                        }
                    }
                }],
                "transitions": [{
                    "targetStepId": "s_child1"
                }],
            },
            {
                "id": "s_child1",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "companionAgentWorkflow": empty_child["name"]
                },
                "transitions": [{
                    "targetStepId": "s_child2"
                }],
            },
            {
                "id": "s_child2",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "companionAgentWorkflow": empty_child["name"]
                },
            },
        ],
    }
    report = validate_workflow_batch([bad_parent, empty_child])
    err_codes = {e.code for e in report.errors}
    warn_codes = {w.code for w in report.warnings}
    assert {
        "INVALID_NESTED_WORKFLOW_FIELD",
        "CROSS_LOCATION_NESTED_WORKFLOW",
        "DISALLOWED_NESTED_WORKFLOW",
        "NESTED_CHILD_ROOT_IS_END",
    }.issubset(err_codes)
    assert "DUPLICATE_NESTED_WORKFLOW" in warn_codes

    # Verify AA_MIGRATE_READONLY blocks mutating workflow import-batch
    wf_file = tmp_path / "valid.json"
    wf_file.write_text(json.dumps(_valid_workflow()), encoding="utf-8")
    monkeypatch.setenv("AA_MIGRATE_READONLY", "prod-locked")
    assert main([
        "workflow",
        "import-batch",
        str(wf_file),
        "--project",
        "prod-locked",
        "--yes",
    ]) == 1
