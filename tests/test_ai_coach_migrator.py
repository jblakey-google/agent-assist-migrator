"""Unit tests for legacy AI Coach (Generator) to CompanionAgent conversion."""

from __future__ import annotations

import json
from pathlib import Path

from agent_assist_migrator.ai_coach_migrator import convert_ai_coach_generator
from agent_assist_migrator.cli import main


def test_convert_ai_coach_generator_maps_instructions_tools_and_triggers(
    tmp_path: Path,) -> None:
    generator = {
        "name": "projects/src/locations/global/generators/ai-coach-billing",
        "displayName": "Billing AI Coach",
        "description": "Legacy billing coaching generator.",
        "triggerEvent": "END_OF_UTTERANCE",
        "agentCoachingContext": {
            "overarchingGuidance":
                "Be concise. Do not trigger on greetings or goodbyes.",
            "instructions": [
                {
                    "displayName":
                        "Lookup Invoice",
                    "condition":
                        "Customer asks about a bill",
                    "agentAction":
                        "Share the balance from {@TOOL: lookup_bill}",
                    "triggeringEvent":
                        "CUSTOMER_MESSAGE",
                },
                {
                    "displayName":
                        "Manual Search",
                    "condition":
                        "Agent requests policy search",
                    "agentAction":
                        "Run {@TOOL: policy_ds} and {@TOOL: client_fn}",
                    "triggeringEvent":
                        "MANUAL_CALL",
                },
                {
                    "displayName": "Post Tool Followup",
                    "condition": "After tool finishes",
                    "agentAction": "Summarize result.",
                    "triggeringEvent": "TOOL_CALL_COMPLETION",
                },
            ],
        },
    }
    tools = [
        {
            "name": "projects/src/locations/global/tools/t1",
            "toolKey": "lookup_bill",
            "displayName": "Lookup Bill",
            "openApiSpec": {
                "textSchema": "openapi: 3.0.0"
            },
        },
        {
            "name": "projects/src/locations/global/tools/t2",
            "toolKey": "policy_ds",
            "displayName": "Policy Datastore",
            "dataStoreSpec": {
                "dataStore": "projects/src/locations/global/dataStores/ds1"
            },
        },
        {
            "name": "projects/src/locations/global/tools/t3",
            "toolKey": "client_fn",
            "displayName": "Client Function",
            "functionSpec": {
                "inputSchema": {
                    "type": "OBJECT"
                },
                "outputSchema": {
                    "type": "OBJECT"
                },
            },
        },
    ]

    ca, ces_tools, report = convert_ai_coach_generator(
        generator,
        tools=tools,
        project_id="dst-proj",
        location="us",
        ces_app="projects/dst-proj/locations/us/apps/billing-app",
    )

    assert ca["name"] == (
        "projects/dst-proj/locations/us/companionAgents/billing_ai_coach")
    skill_cfg = ca["skillConfigs"][0]
    assert skill_cfg["skillTriggeringEvent"] == "END_OF_UTTERANCE"
    gis = skill_cfg["guidanceSkillConfig"]["guidanceInstructions"]
    assert len(gis) == 3
    assert gis[0]["triggerEvent"] == "CUSTOMER_MESSAGE"
    assert "triggerEvent" not in gis[1]
    assert "triggerEvent" not in gis[2]

    assert len(ces_tools) == 3
    specs_by_tool = {s["cesTool"]: s for s in ca["cesToolSpecs"]}
    # policy_ds referenced under MANUAL_CALL -> reactiveEnabled=True
    ds_spec = specs_by_tool[
        "projects/dst-proj/locations/us/apps/billing-app/tools/policy_ds"]
    assert ds_spec.get("reactiveEnabled") is True
    # clientFunction never gets reactiveEnabled=True
    cf_spec = specs_by_tool[
        "projects/dst-proj/locations/us/apps/billing-app/tools/client_fn"]
    assert cf_spec.get("proactiveEnabled") is True
    assert "reactiveEnabled" not in cf_spec

    warn_codes = {w["code"] for w in report["warnings"]}
    assert {
        "PROACTIVE_ONLY_TOOL_IN_MANUAL_CALL",
        "UNSUPPORTED_TRIGGER_EVENT",
        "WORKFLOW_CANDIDATE",
    }.issubset(warn_codes)

    # CLI roundtrip on standalone generator JSON
    gen_file = tmp_path / "gen.json"
    gen_file.write_text(json.dumps(generator), encoding="utf-8")
    out_dir = tmp_path / "migrated_out"
    assert main([
        "migrate-ai-coach",
        str(gen_file),
        "--out",
        str(out_dir),
        "--project",
        "dst-proj",
        "--location",
        "us",
    ]) == 0
    assert (out_dir / "companion_agents" / "billing_ai_coach.json").exists()
    assert (out_dir / "ai_coach_migration_report.json").exists()
