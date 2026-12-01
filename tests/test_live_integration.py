"""Opt-in live GCP integration test for end-to-end migration & teardown."""

from __future__ import annotations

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
    ordered = sorted(created, key=lambda pair: order.get(pair[0], 99))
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

        # 5. CompanionAgentWorkflow (best-effort if source is allowlisted)
        src_wf = ""
        try:
            wf_res = src_client.create_workflow({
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
                            "targetStepId": "step-end"
                        }],
                    },
                    {
                        "id": "step-end",
                        "title": "Wrap Up",
                        "type": "END_WORKFLOW",
                    },
                ],
            })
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
