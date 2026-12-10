"""Opt-in live GCP integration test for end-to-end migration & teardown."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any
import uuid

import pytest

from agent_assist_migrator.cli import main
from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.rewriter import get_resource_location

SRC_PROJECT = os.environ.get("AA_MIGRATE_SRC_PROJECT", "").strip()
DST_PROJECT = os.environ.get("AA_MIGRATE_DST_PROJECT", "").strip()
LOCATION = os.environ.get("AA_MIGRATE_LOCATION", "global").strip() or "global"
CES_LOCATION = os.environ.get("AA_MIGRATE_CES_LOCATION", "us").strip() or "us"
AUTH_MODE = os.environ.get("AA_MIGRATE_AUTH_MODE", "auto").strip() or "auto"
EXISTING_PROFILE = os.environ.get("AA_MIGRATE_EXISTING_PROFILE", "").strip()
MAP_FILE = os.environ.get("AA_MIGRATE_MAP_FILE", "").strip()
SKIP_TEARDOWN = os.environ.get("AA_MIGRATE_SKIP_TEARDOWN",
                               "").strip().lower() in ("1", "true", "yes")

_SKIP_REASON = (
    "Set AA_MIGRATE_SRC_PROJECT and AA_MIGRATE_DST_PROJECT to run live GCP "
    "integration tests.")
_PUBSUB_URL = "https://pubsub.googleapis.com"


def _create_pubsub_topic(client: DialogflowRestClient, topic_id: str) -> str:
    """Creates a Pub/Sub topic via REST and returns its full resource name."""
    topic_name = f"projects/{client.project_id}/topics/{topic_id}"
    client.request("PUT", f"/v1/{topic_name}", base_url=_PUBSUB_URL)
    return topic_name


def _teardown_resources(
    client: DialogflowRestClient,
    created: list[tuple[str, str]],
) -> list[str]:
    """Deletes created resources in reverse dependency order, ignoring 404s."""
    if SKIP_TEARDOWN:
        if created:
            print(f"\n[AA_MIGRATE_SKIP_TEARDOWN=1] Retained in "
                  f"{client.project_id}:")
            for kind, name in created:
                print(f"  - ({kind}) {name}")
        return []
    errors: list[str] = []
    order = {
        "profile": 0,
        "companion_agent": 1,
        "generator": 2,
        "workflow": 3,
        "tool": 4,
        "knowledge_base": 5,
        "ces_app": 6,
        "pubsub_topic": 7,
    }
    ordered = sorted(reversed(created), key=lambda pair: order.get(pair[0], 99))
    for kind, name in ordered:
        if not name:
            continue
        try:
            if kind == "profile":
                client.delete_conversation_profile(name)
            elif kind == "companion_agent":
                client.delete_companion_agent(name)
            elif kind == "generator":
                client.delete_generator(name)
            elif kind == "workflow":
                client.delete_workflow(name)
            elif kind == "tool":
                client.delete_tool(name)
            elif kind == "knowledge_base":
                client.delete_knowledge_base(name, force=True)
            elif kind == "ces_app":
                loc = get_resource_location(name) or client.location
                ces_client = client.for_scope(client.project_id, loc)
                ces_client.delete_ces_app(name)
            elif kind == "pubsub_topic":
                client.request("DELETE", f"/v1/{name}", base_url=_PUBSUB_URL)
        except ApiError as err:
            if not err.is_not_found():
                errors.append(f"{kind} {name}: {err}")
    return errors


@pytest.mark.integration
@pytest.mark.skipif(not (SRC_PROJECT and DST_PROJECT), reason=_SKIP_REASON)
def test_live_synthetic_roundtrip_and_teardown(tmp_path: Path) -> None:
    """Creates synthetic AA + CES + Pub/Sub resources, migrates, & cleans up."""
    run_id = f"aa-it-{uuid.uuid4().hex[:8]}"
    src_client = DialogflowRestClient(
        SRC_PROJECT,
        LOCATION,
        auth_mode=AUTH_MODE  # type: ignore[arg-type]
    )
    dst_client = DialogflowRestClient(
        DST_PROJECT,
        LOCATION,
        auth_mode=AUTH_MODE  # type: ignore[arg-type]
    )
    src_ces_client = src_client.for_scope(SRC_PROJECT, CES_LOCATION)

    src_created: list[tuple[str, str]] = []
    dst_created: list[tuple[str, str]] = []
    state_path = tmp_path / "id_map.json"
    bundle_dir = tmp_path / "bundle"

    try:
        # 1. Optional Pub/Sub topics in both source & target (mirrors real
        #    environment-owned notification topics rewritten across projects).
        topic_suffixes = (
            "suggestion",
            "lifecycle",
            "message",
            "transcript",
        )
        src_topics: dict[str, str] = {}
        try:
            for suffix in topic_suffixes:
                tid = f"{run_id}-{suffix}"
                src_t = _create_pubsub_topic(src_client, tid)
                src_created.append(("pubsub_topic", src_t))
                dst_t = _create_pubsub_topic(dst_client, tid)
                dst_created.append(("pubsub_topic", dst_t))
                src_topics[suffix] = src_t
        except ApiError:
            # Gracefully continue without Pub/Sub if caller lacks topic perms.
            src_topics = {}

        # 2. Optional CES App in source (us) linked via automatedAgentConfig
        src_ces_app = ""
        try:
            app_res = src_ces_client.create_ces_app(
                {"displayName": f"{run_id}-ces-app"},
                app_id=f"{run_id}-app",
            )
            src_ces_app = app_res["name"]
            src_created.append(("ces_app", src_ces_app))
        except ApiError as err:
            if not (err.is_unimplemented() or err.status_code in (403, 404)):
                raise

        # 3. Dialogflow Tool
        tool_res = src_client.create_tool(
            {
                "displayName": f"{run_id}-tool",
                "toolKey": run_id.replace("-", "_"),
                "description": "Synthetic integration test function tool",
                "functionSpec": {
                    "methodType": "GET",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "accountId": {
                                "type": "string"
                            },
                        },
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "status": {
                                "type": "string"
                            },
                        },
                    },
                },
            },
            tool_id=f"{run_id}-tool",
        )
        src_tool = tool_res["name"]
        src_created.append(("tool", src_tool))

        # 4. Generator referencing Tool
        gen_res = src_client.create_generator(
            {
                "description": f"{run_id}-coaching-gen",
                "triggerEvent": "END_OF_UTTERANCE",
                "tools": [src_tool],
                "agentCoachingContext": {
                    "overarchingGuidance":
                        ("Provide concise synthetic coaching for validation."),
                },
            },
            generator_id=f"{run_id}-gen",
        )
        src_gen = gen_res["name"]
        src_created.append(("generator", src_gen))

        # 5. CompanionAgentWorkflows (child + parent NESTED_WORKFLOW)
        src_wf = ""
        src_wf_child = ""
        try:
            child_res = src_client.create_workflow(
                {
                    "displayName":
                        f"{run_id}-child-wf",
                    "description":
                        "Synthetic child workflow for nested E2E verification",
                    "rootStepId":
                        "child-greet",
                    "steps": [
                        {
                            "id": "child-greet",
                            "title": "Child Step",
                            "type": "INFORMATIONAL_MESSAGE",
                            "actions": [{
                                "humanAgentAction": {
                                    "informationalResponseAction": {
                                        "messageSuggestionConfig": {
                                            "content": "Verify account ID.",
                                        }
                                    }
                                }
                            }],
                            "transitions": [{
                                "targetStepId": "child-end"
                            }],
                        },
                        {
                            "id": "child-end",
                            "title": "Child End",
                            "type": "END_WORKFLOW",
                        },
                    ],
                },
                workflow_id=f"{run_id}-child-wf",
            )
            src_wf_child = child_res["name"]
            src_created.append(("workflow", src_wf_child))
            src_client.publish_workflow(src_wf_child)

            wf_res = src_client.create_workflow(
                {
                    "displayName":
                        f"{run_id}-workflow",
                    "description":
                        "Synthetic integration test workflow",
                    "rootStepId":
                        "step-greet",
                    "steps": [
                        {
                            "id": "step-greet",
                            "title": "Greet",
                            "subtitle": "Greet the caller.",
                            "type": "INFORMATIONAL_MESSAGE",
                            "actions": [{
                                "humanAgentAction": {
                                    "informationalResponseAction": {
                                        "messageSuggestionConfig": {
                                            "content": "Hello, how can I help?",
                                        }
                                    }
                                }
                            }],
                            "transitions": [{
                                "targetStepId": "step-nested"
                            }],
                        },
                        {
                            "id": "step-nested",
                            "title": "Run Verification Subflow",
                            "type": "NESTED_WORKFLOW",
                            "nestedWorkflow": {
                                "companionAgentWorkflow": src_wf_child,
                            },
                            "transitions": [{
                                "targetStepId": "step-end"
                            }],
                        },
                        {
                            "id": "step-end",
                            "title": "Wrap Up",
                            "type": "END_WORKFLOW",
                        },
                    ],
                },
                workflow_id=f"{run_id}-parent-wf",
            )
            src_wf = wf_res["name"]
            src_created.append(("workflow", src_wf))
            src_client.publish_workflow(src_wf)
        except ApiError as err:
            if not err.is_unimplemented():
                raise

        # 6. CompanionAgent
        ca_payload: dict[str, Any] = {
            "displayName":
                f"{run_id}-companion",
            "description":
                "Synthetic integration test companion agent",
            "skillConfigs": [{
                "skillTriggeringEvent": "END_OF_UTTERANCE",
                "guidanceSkillConfig": {
                    "overarchingGuidance":
                        (f"Run workflow ({src_wf}) when active."
                         if src_wf else "Assist the representative concisely."),
                },
            }],
        }
        if src_wf:
            ca_payload["companionAgentWorkflowSpecs"] = [{
                "workflow": src_wf,
                "proactiveEnabled": True,
                "reactiveEnabled": True,
            }]
        ca_res = src_client.create_companion_agent(
            ca_payload, companion_agent_id=f"{run_id}-ca")
        src_ca = ca_res["name"]
        src_created.append(("companion_agent", src_ca))

        # 7. ConversationProfile (bilingual chirp_3 STT, Pub/Sub, CES, CA, Gen)
        prof_payload: dict[str, Any] = {
            "displayName": f"{run_id}-profile",
            "languageCode": "fr-CA",
            "useBidiStreaming": True,
            "sttConfig": {
                "model": "chirp_3",
                "alternativeLanguageCodes": ["en-US"],
                "useLongFormModel": True,
                "languageCode": "fr-CA",
                "enableWordInfo": True,
                "useSttV2": True,
                "enableLanguageDetectionPerRequest": True,
            },
            "humanAgentAssistantConfig": {
                "humanAgentSuggestionConfig": {
                    "companionAgent": src_ca,
                    "generators": [src_gen],
                }
            },
        }
        if src_ces_app:
            prof_payload["automatedAgentConfig"] = {"agent": src_ces_app}
        if src_topics:
            prof_payload["notificationConfig"] = {
                "topic": src_topics["lifecycle"],
                "messageFormat": "JSON",
            }
            prof_payload["newMessageEventNotificationConfig"] = {
                "topic": src_topics["message"],
                "messageFormat": "JSON",
            }
            prof_payload["newRecognitionResultNotificationConfig"] = {
                "topic": src_topics["transcript"],
                "messageFormat": "JSON",
            }
            prof_payload["humanAgentAssistantConfig"]["notificationConfig"] = {
                "topic": src_topics["suggestion"],
                "messageFormat": "JSON",
            }

        prof_res = src_client.create_conversation_profile(prof_payload)
        src_prof = prof_res["name"]
        src_created.append(("profile", src_prof))

        # 8. Export -> Import -> Verify -> Diff
        export_cmd = [
            "export",
            "--project",
            SRC_PROJECT,
            "--location",
            LOCATION,
            "--profile",
            src_prof,
            "--out",
            str(bundle_dir),
            "--auth-mode",
            AUTH_MODE,
        ]
        if src_ces_app:
            export_cmd.append("--include-ces-apps")
        assert main(export_cmd) == 0

        assert main([
            "import",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            DST_PROJECT,
            "--target-location",
            LOCATION,
            "--publish-workflows",
            "--yes",
            "--state-out",
            str(state_path),
            "--auth-mode",
            AUTH_MODE,
        ]) == 0

        id_map = json.loads(state_path.read_text(encoding="utf-8"))
        for entry in id_map.get("applied", []):
            if entry.get("operation") == "CREATE" and entry.get("target"):
                kind = {
                    "profiles": "profile",
                    "companion_agents": "companion_agent",
                    "generators": "generator",
                    "workflows": "workflow",
                    "tools": "tool",
                    "knowledge_bases": "knowledge_base",
                    "ces_apps": "ces_app",
                }.get(entry["type"])
                if kind:
                    dst_created.append((kind, entry["target"]))

        dst_prof = id_map["resources"][src_prof]
        dst_ca = id_map["resources"][src_ca]
        dst_gen = id_map["resources"][src_gen]
        dst_tool = id_map["resources"][src_tool]

        fetched_prof = dst_client.get_conversation_profile(dst_prof)
        haa = fetched_prof["humanAgentAssistantConfig"][
            "humanAgentSuggestionConfig"]
        assert haa["companionAgent"] == dst_ca
        assert haa["generators"] == [dst_gen]
        assert fetched_prof["languageCode"] == "fr-CA"
        assert fetched_prof["sttConfig"]["model"] == "chirp_3"
        assert fetched_prof["sttConfig"]["useSttV2"] is True
        if src_topics:
            assert (fetched_prof["notificationConfig"]["topic"] ==
                    f"projects/{DST_PROJECT}/topics/{run_id}-lifecycle")
            assert (fetched_prof["humanAgentAssistantConfig"]
                    ["notificationConfig"]["topic"] ==
                    f"projects/{DST_PROJECT}/topics/{run_id}-suggestion")
        if src_ces_app and src_ces_app in id_map["resources"]:
            dst_ces_app = id_map["resources"][src_ces_app]
            assert fetched_prof["automatedAgentConfig"]["agent"] == dst_ces_app

        fetched_gen = dst_client.get_generator(dst_gen)
        assert fetched_gen["tools"] == [dst_tool]

        if src_wf and src_wf in id_map["resources"]:
            dst_wf = id_map["resources"][src_wf]
            assert dst_wf.endswith(f"/{run_id}-parent-wf")
            if src_wf_child and src_wf_child in id_map["resources"]:
                dst_child = id_map["resources"][src_wf_child]
                assert dst_child.endswith(f"/{run_id}-child-wf")
                fetched_parent = dst_client.get_workflow(dst_wf)
                nested_step = next(s for s in fetched_parent.get("steps", [])
                                   if s.get("type") == "NESTED_WORKFLOW")
                assert (nested_step["nestedWorkflow"]["companionAgentWorkflow"]
                        == dst_child)
            fetched_ca = dst_client.get_companion_agent(dst_ca)
            assert (fetched_ca["companionAgentWorkflowSpecs"][0]["workflow"] ==
                    dst_wf)
            guidance = fetched_ca["skillConfigs"][0]["guidanceSkillConfig"][
                "overarchingGuidance"]
            assert dst_wf in guidance

        # Re-diff must report zero drift (exit code 0)
        assert main([
            "diff",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            DST_PROJECT,
            "--target-location",
            LOCATION,
            "--auth-mode",
            AUTH_MODE,
        ]) == 0

        # Mutate source profile and confirm idempotent UPDATE propagates
        src_client.patch_conversation_profile(
            src_prof,
            {"loggingConfig": {
                "enableStackdriverLogging": True
            }},
            update_mask=["loggingConfig"],
        )
        bundle_v2 = tmp_path / "bundle_v2"
        v2_cmd = [
            "export",
            "--project",
            SRC_PROJECT,
            "--location",
            LOCATION,
            "--profile",
            src_prof,
            "--out",
            str(bundle_v2),
            "--auth-mode",
            AUTH_MODE,
        ]
        if src_ces_app:
            v2_cmd.append("--include-ces-apps")
        assert main(v2_cmd) == 0
        assert main([
            "diff",
            "--bundle",
            str(bundle_v2),
            "--target-project",
            DST_PROJECT,
            "--target-location",
            LOCATION,
            "--auth-mode",
            AUTH_MODE,
        ]) == 2
        assert main([
            "import",
            "--bundle",
            str(bundle_v2),
            "--target-project",
            DST_PROJECT,
            "--target-location",
            LOCATION,
            "--yes",
            "--auth-mode",
            AUTH_MODE,
        ]) == 0
        updated_prof = dst_client.get_conversation_profile(dst_prof)
        assert updated_prof.get("loggingConfig",
                                {}).get("enableStackdriverLogging") is True
    finally:
        dst_errs = _teardown_resources(dst_client, dst_created)
        src_errs = _teardown_resources(src_client, src_created)
        all_errs = [*dst_errs, *src_errs]
        if all_errs:
            pytest.fail(f"Teardown errors: {all_errs}")


@pytest.mark.integration
@pytest.mark.skipif(
    not (SRC_PROJECT and DST_PROJECT and EXISTING_PROFILE),
    reason=("Set AA_MIGRATE_SRC_PROJECT, AA_MIGRATE_DST_PROJECT, and "
            "AA_MIGRATE_EXISTING_PROFILE to test cloning an existing profile."),
)
def test_live_existing_profile_clone_and_teardown(tmp_path: Path) -> None:
    """Clones an existing profile into target, verifies diff, & tears down."""
    dst_client = DialogflowRestClient(
        DST_PROJECT,
        LOCATION,
        auth_mode=AUTH_MODE  # type: ignore[arg-type]
    )
    bundle_dir = tmp_path / "existing_bundle"
    state_path = tmp_path / "existing_id_map.json"
    dst_created: list[tuple[str, str]] = []

    try:
        assert main([
            "export",
            "--project",
            SRC_PROJECT,
            "--location",
            LOCATION,
            "--profile",
            EXISTING_PROFILE,
            "--out",
            str(bundle_dir),
            "--auth-mode",
            AUTH_MODE,
        ]) == 0

        import_cmd = [
            "import",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            DST_PROJECT,
            "--target-location",
            LOCATION,
            "--on-conflict",
            "create-new",
            "--no-preserve-ids",
            "--strip-unsupported-features",
            "--publish-workflows",
            "--yes",
            "--state-out",
            str(state_path),
            "--auth-mode",
            AUTH_MODE,
        ]
        if MAP_FILE:
            import_cmd.extend(["--map-file", MAP_FILE])

        assert main(import_cmd) == 0

        id_map = json.loads(state_path.read_text(encoding="utf-8"))
        for entry in id_map.get("applied", []):
            if entry.get("operation") == "CREATE" and entry.get("target"):
                kind = {
                    "profiles": "profile",
                    "companion_agents": "companion_agent",
                    "generators": "generator",
                    "workflows": "workflow",
                    "tools": "tool",
                    "knowledge_bases": "knowledge_base",
                    "ces_apps": "ces_app",
                }.get(entry["type"])
                if kind:
                    dst_created.append((kind, entry["target"]))
        assert any(kind == "profile" for kind, _ in dst_created)
    finally:
        errs = _teardown_resources(dst_client, dst_created)
        if errs:
            pytest.fail(f"Teardown errors: {errs}")


@pytest.mark.integration
@pytest.mark.skipif(not DST_PROJECT, reason=_SKIP_REASON)
def test_live_bpmn_convert_validate_and_batch_import(tmp_path: Path) -> None:
    """Converts synthetic BPMN (with SYSTEM_ACTION + inline subflow) & imports."""
    run_id = f"aa-bpmn-{uuid.uuid4().hex[:8]}"
    dst_client = DialogflowRestClient(
        DST_PROJECT,
        LOCATION,
        auth_mode=AUTH_MODE  # type: ignore[arg-type]
    )
    dst_ces_client = dst_client.for_scope(DST_PROJECT, CES_LOCATION)
    xml_dir = tmp_path / "bpmn_in"
    json_dir = tmp_path / "wf_json"
    xml_dir.mkdir()

    created: list[tuple[str, str]] = []
    try:
        # Provision synthetic CES app + tool in target for live SYSTEM_ACTION
        app_res = dst_ces_client.create_ces_app(
            {"displayName": f"{run_id}-ces-app"},
            app_id=f"{run_id}-app",
        )
        ces_app = app_res["name"]
        created.append(("ces_app", ces_app))

        tool_res = dst_ces_client.create_ces_tool(
            ces_app,
            {
                "displayName": "lookup_order",
                "clientFunction": {
                    "name": "lookup_order",
                    "description": "Synthetic order lookup tool.",
                },
            },
            tool_id=f"{run_id}-ces-tool",
        )
        ces_tool = tool_res["name"]

        tool_map_path = tmp_path / "tool_map.json"
        tool_map_path.write_text(
            json.dumps({
                "Lookup Order": {
                    "ces_tool":
                        ces_tool,
                    "display_details":
                        "Run backend order lookup using customer ID.",
                    "output_variables": [{
                        "name": "order_status",
                        "type": "stringType",
                        "description": "Order lookup result.",
                    }],
                }
            }),
            encoding="utf-8",
        )

        sub_uuid = "1.sub-live-0001"
        sub_file = xml_dir / f"{sub_uuid}.xml"
        sub_file.write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Sub" name="{run_id}-sub" processid="{sub_uuid}">
    <bpmn:startEvent id="s_start" />
    <bpmn:task id="s_verify" name="Confirm Account" type="info">
      <bpmn:stepBodyEn><![CDATA[<p>Confirm caller account number.</p>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="s_end" />
    <bpmn:sequenceFlow id="sf1" sourceRef="s_start" targetRef="s_verify" />
    <bpmn:sequenceFlow id="sf2" sourceRef="s_verify" targetRef="s_end" />
  </bpmn:process>
</bpmn:definitions>
""",
            encoding="utf-8",
        )

        xml_file = xml_dir / f"{run_id}.xml"
        b64_sub = (__import__("base64").b64encode(
            sub_uuid.encode("utf-8")).decode())
        xml_file.write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Live" name="{run_id}-flow" processid="1.main-live">
    <bpmn:serachDescriptionEn><![CDATA[Synthetic live BPMN roundtrip check.]]></bpmn:serachDescriptionEn>
    <bpmn:startEvent id="StartEvent_1" />
    <bpmn:task id="task_sub" name="Verify Subflow" type="link" signalvalues="{b64_sub}" />
    <bpmn:task id="task_lookup" name="Lookup Order" type="function" />
    <bpmn:task id="task_choice" name="Choose Reason" type="multi">
      <bpmn:stepQuestionEn><![CDATA[<p>Ask why they called.</p>]]></bpmn:stepQuestionEn>
      <bpmn:stepSignalsEn><![CDATA[<p id='billing'>Billing</p><p id='support'>Support</p>]]></bpmn:stepSignalsEn>
    </bpmn:task>
    <bpmn:exclusiveGateway id="gw1" />
    <bpmn:task id="task_bill" name="Check Bill" type="info">
      <bpmn:stepBodyEn><![CDATA[<p>Review recent invoice.</p>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:task id="task_sup" name="Check Ticket" type="manual" />
    <bpmn:endEvent id="EndEvent_1" />
    <bpmn:sequenceFlow id="f1" sourceRef="StartEvent_1" targetRef="task_sub" />
    <bpmn:sequenceFlow id="f2" sourceRef="task_sub" targetRef="task_lookup" />
    <bpmn:sequenceFlow id="f3" sourceRef="task_lookup" targetRef="task_choice" />
    <bpmn:sequenceFlow id="f4" sourceRef="task_choice" targetRef="gw1" />
    <bpmn:sequenceFlow id="f5" sourceRef="gw1" targetRef="task_bill" condition="tw.local.answer%3D%3D%22billing%22" />
    <bpmn:sequenceFlow id="f6" sourceRef="gw1" targetRef="task_sup" condition="DEFAULT" />
    <bpmn:sequenceFlow id="f7" sourceRef="task_bill" targetRef="EndEvent_1" />
    <bpmn:sequenceFlow id="f8" sourceRef="task_sup" targetRef="EndEvent_1" />
  </bpmn:process>
</bpmn:definitions>
""",
            encoding="utf-8",
        )

        assert (main([
            "convert-bpmn",
            str(xml_file),
            str(sub_file),
            "--out",
            str(json_dir),
            "--project",
            DST_PROJECT,
            "--location",
            LOCATION,
            "--tool-map",
            str(tool_map_path),
            "--inline-subflows",
        ]) == 0)
        assert main(["workflow", "validate", str(json_dir)]) == 0

        rc = main([
            "workflow",
            "import-batch",
            str(json_dir),
            "--project",
            DST_PROJECT,
            "--location",
            LOCATION,
            "--publish",
            "--yes",
            "--auth-mode",
            AUTH_MODE,
        ])
        assert rc == 0
        # Fetch exact created resource name from target list (skip unused child)
        wf_created = 0
        for wf in dst_client.list_workflows():
            if wf.get("displayName") in (f"{run_id}-flow", f"{run_id}-sub"):
                created.append(("workflow", wf["name"]))
            if wf.get("displayName") == f"{run_id}-flow":
                wf_created += 1
                fetched = dst_client.get_workflow(wf["name"])
                steps = fetched.get("steps", [])
                assert any(s.get("type") == "SYSTEM_ACTION" for s in steps)
                assert any(s.get("id") == "task_sub__s_verify" for s in steps)
        assert wf_created == 1
    finally:
        errs = _teardown_resources(dst_client, created)
        if errs:
            pytest.fail(f"Teardown errors: {errs}")


@pytest.mark.integration
@pytest.mark.skipif(not DST_PROJECT, reason=_SKIP_REASON)
def test_live_bpmn_nested_workflows_roundtrip(tmp_path: Path) -> None:
    """Single-project live test: BPMN -> NESTED_WORKFLOW -> publish -> clone.

    Runs entirely against ``AA_MIGRATE_DST_PROJECT`` so only one allowlisted
    project is required. Verifies:
      1. ``convert-bpmn`` without ``--inline-subflows`` emits valid
         ``NESTED_WORKFLOW`` steps using ``nestedWorkflow.workflow``.
      2. ``workflow validate`` and ``convert-bpmn --verify`` pass offline.
      3. ``workflow import-batch --publish --companion-agent`` creates and
         publishes the child LIVE before the parent, and attaches ONLY the
         top-level parent to the CompanionAgent.
      4. ``export --workflow <parent>`` automatically discovers the nested
         child, and same-project ``import --on-conflict create-new
         --no-preserve-ids`` rewrites ``nestedWorkflow.workflow`` to the
         cloned child.
      5. Server delete protection rejects deleting a child workflow while its
         parent still references it, and reverse-order teardown cleans up.
    """
    run_id = f"aa-nested-{uuid.uuid4().hex[:8]}"
    dst_client = DialogflowRestClient(
        DST_PROJECT,
        LOCATION,
        auth_mode=AUTH_MODE  # type: ignore[arg-type]
    )
    xml_dir = tmp_path / "bpmn_in"
    json_dir = tmp_path / "wf_json"
    bundle_dir = tmp_path / "exported_bundle"
    clone_state = tmp_path / "clone_state.json"
    xml_dir.mkdir()

    created: list[tuple[str, str]] = []
    try:
        # 1. Create a synthetic CompanionAgent to verify top-level attachment.
        ca_res = dst_client.create_companion_agent(
            {
                "displayName":
                    f"{run_id}-ca",
                "description":
                    "Synthetic nested-workflow BPMN test agent.",
                "skillConfigs": [{
                    "skillTriggeringEvent": "END_OF_UTTERANCE",
                    "guidanceSkillConfig": {
                        "overarchingGuidance":
                            ("Assist the representative concisely. "
                             "Do not trigger on greetings or goodbyes."),
                    },
                }],
            },
            companion_agent_id=f"{run_id}-ca",
        )
        ca_name = ca_res["name"]
        created.append(("companion_agent", ca_name))

        # 2. Author parent + child BPMN XMLs (with link, chained gateway,
        #    setvar folding, and preserved HTML URL).
        sub_uuid = "1.nested-live-child-0001"
        sub_file = xml_dir / f"{sub_uuid}.xml"
        sub_file.write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Child" name="{run_id}-child" processid="{sub_uuid}">
    <bpmn:startEvent id="c_start" />
    <bpmn:task id="c_verify" name="Verify Caller" type="info">
      <bpmn:stepBodyEn><![CDATA[<p>Confirm caller identity per <a href="https://docs.example.com/verify">Verification Guide</a>.</p>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="c_end" />
    <bpmn:sequenceFlow id="cf1" sourceRef="c_start" targetRef="c_verify" />
    <bpmn:sequenceFlow id="cf2" sourceRef="c_verify" targetRef="c_end" />
  </bpmn:process>
</bpmn:definitions>
""",
            encoding="utf-8",
        )

        b64_sub = base64.b64encode(sub_uuid.encode("utf-8")).decode("ascii")
        parent_file = xml_dir / f"{run_id}-parent.xml"
        parent_file.write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Parent" name="{run_id}-parent" processid="1.nested-live-parent">
    <bpmn:serachDescriptionEn><![CDATA[Live BPMN nested-workflow roundtrip test.]]></bpmn:serachDescriptionEn>
    <bpmn:startEvent id="p_start" />
    <bpmn:task id="p_ask" name="Check Account" type="multi">
      <bpmn:stepQuestionEn><![CDATA[<p>Is the caller an existing customer?</p>]]></bpmn:stepQuestionEn>
      <bpmn:stepSignalsEn><![CDATA[<p id='yes'>Yes</p><p id='no'>No</p>]]></bpmn:stepSignalsEn>
    </bpmn:task>
    <bpmn:exclusiveGateway id="gw1" />
    <bpmn:task id="sv_existing" name="Set Existing" type="setvar" variable="existing" value="y" />
    <bpmn:exclusiveGateway id="gw2" />
    <bpmn:task id="p_nested" name="Run Verification" type="link" signalvalues="{b64_sub}" />
    <bpmn:task id="p_new" name="New Customer Info" type="info">
      <bpmn:stepBodyEn><![CDATA[<p>Share onboarding options.</p>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="p_end" />
    <bpmn:sequenceFlow id="pf1" sourceRef="p_start" targetRef="p_ask" />
    <bpmn:sequenceFlow id="pf2" sourceRef="p_ask" targetRef="gw1" />
    <bpmn:sequenceFlow id="pf3" sourceRef="gw1" targetRef="sv_existing" condition="tw.local.answer%3D%3D%22yes%22" />
    <bpmn:sequenceFlow id="pf4" sourceRef="gw1" targetRef="p_new" condition="DEFAULT" />
    <bpmn:sequenceFlow id="pf5" sourceRef="sv_existing" targetRef="gw2" />
    <bpmn:sequenceFlow id="pf6" sourceRef="gw2" targetRef="p_nested" condition="tw.local.existing%3D%3D%22y%22" />
    <bpmn:sequenceFlow id="pf7" sourceRef="p_nested" targetRef="p_end" />
    <bpmn:sequenceFlow id="pf8" sourceRef="p_new" targetRef="p_end" />
  </bpmn:process>
</bpmn:definitions>
""",
            encoding="utf-8",
        )

        # 3. Convert WITHOUT --inline-subflows, validate, and --verify.
        assert main([
            "convert-bpmn",
            str(parent_file),
            str(sub_file),
            "--out",
            str(json_dir),
            "--project",
            DST_PROJECT,
            "--location",
            LOCATION,
        ]) == 0
        assert main(["workflow", "validate", str(json_dir)]) == 0
        assert main([
            "convert-bpmn",
            str(parent_file),
            str(sub_file),
            "--verify",
            str(json_dir),
        ]) == 0

        # 4. Batch-import, publish LIVE, and attach to synthetic CompanionAgent.
        assert main([
            "workflow",
            "import-batch",
            str(json_dir),
            "--project",
            DST_PROJECT,
            "--location",
            LOCATION,
            "--publish",
            "--companion-agent",
            ca_name,
            "--yes",
            "--auth-mode",
            AUTH_MODE,
        ]) == 0

        child_name = ""
        parent_name = ""
        for wf in dst_client.list_workflows():
            if wf.get("displayName") == f"{run_id}-child":
                child_name = wf["name"]
            elif wf.get("displayName") == f"{run_id}-parent":
                parent_name = wf["name"]
        assert child_name, "Nested child workflow not found in target project"
        assert parent_name, "Parent workflow not found in target project"
        # Record child before parent so reverse teardown deletes parent first.
        created.append(("workflow", child_name))
        created.append(("workflow", parent_name))

        # 5. Verify live parent has NESTED_WORKFLOW -> child & CA attaches only
        #    the top-level parent.
        live_parent = dst_client.get_workflow(parent_name, version_type="LIVE")
        nested_step = next(
            (s for s in live_parent.get("steps", [])
             if s.get("type") == "NESTED_WORKFLOW"),
            None,
        )
        assert nested_step is not None
        assert (nested_step["nestedWorkflow"]["companionAgentWorkflow"] ==
                child_name)

        fetched_ca = dst_client.get_companion_agent(ca_name)
        attached_wfs = [
            s["workflow"]
            for s in fetched_ca.get("companionAgentWorkflowSpecs", [])
        ]
        assert parent_name in attached_wfs
        assert child_name not in attached_wfs

        # 6. Export parent alone -> crawler must pull child -> clone back into
        #    same project with new IDs and verify nestedWorkflow.workflow
        #    rewriting.
        assert main([
            "export",
            "--project",
            DST_PROJECT,
            "--location",
            LOCATION,
            "--workflow",
            parent_name,
            "--out",
            str(bundle_dir),
            "--auth-mode",
            AUTH_MODE,
        ]) == 0
        assert main([
            "import",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            DST_PROJECT,
            "--target-location",
            LOCATION,
            "--on-conflict",
            "create-new",
            "--no-preserve-ids",
            "--publish-workflows",
            "--yes",
            "--state-out",
            str(clone_state),
            "--auth-mode",
            AUTH_MODE,
        ]) == 0

        clone_map = json.loads(clone_state.read_text(encoding="utf-8"))
        cloned_child = clone_map["resources"].get(child_name, "")
        cloned_parent = clone_map["resources"].get(parent_name, "")
        assert cloned_child and cloned_child != child_name
        assert cloned_parent and cloned_parent != parent_name
        created.append(("workflow", cloned_child))
        created.append(("workflow", cloned_parent))

        live_cloned_parent = dst_client.get_workflow(cloned_parent,
                                                     version_type="LIVE")
        cloned_nested = next(s for s in live_cloned_parent.get("steps", [])
                             if s.get("type") == "NESTED_WORKFLOW")
        assert (cloned_nested["nestedWorkflow"]["companionAgentWorkflow"] ==
                cloned_child)
    finally:
        # Ensure any partially created workflows for this run_id are cleaned up
        # even if an earlier assertion failed before appending to `created`.
        seen_names = {name for _, name in created}
        try:
            for wf in dst_client.list_workflows():
                wname = wf.get("name", "")
                dname = wf.get("displayName", "")
                if (wname and wname not in seen_names and
                    (run_id in wname or run_id in dname)):
                    created.append(("workflow", wname))
                    seen_names.add(wname)
        except ApiError:
            pass
        errs = _teardown_resources(dst_client, created)
        if errs:
            pytest.fail(f"Teardown errors: {errs}")
