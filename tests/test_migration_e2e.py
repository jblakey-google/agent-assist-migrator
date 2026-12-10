"""End-to-end tests for export, plan, import, idempotency, diff, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, TYPE_CHECKING

from agent_assist_migrator.bundle import save_bundle
from agent_assist_migrator.cli import main
from agent_assist_migrator.client import DialogflowRestClient
from agent_assist_migrator.crawler import export_bundle
from agent_assist_migrator.importer import import_bundle
from agent_assist_migrator.models import (
    ActionOp,
    ConfigBundle,
    ConflictPolicy,
    MappingConfig,
    ResourceType,
)
from agent_assist_migrator.planner import build_migration_plan

if TYPE_CHECKING:
    from conftest import FakeCloudStore


def _make_client(store: FakeCloudStore,
                 project: str,
                 location: str = "us") -> DialogflowRestClient:
    return DialogflowRestClient(
        project_id=project,
        location=location,
        access_token="fake-token",
        opener=store.opener,
    )


def test_export_plan_import_and_idempotent_rerun(
    fake_store: FakeCloudStore,) -> None:
    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")

    # 1. Export single profile + transitive deps + CES apps
    bundle = export_bundle(
        src,
        profiles=["prof-en-1"],
        include_ces_apps=True,
    )
    assert bundle.manifest.workflows_status == "exported"
    assert bundle.manifest.counts == {
        "profiles": 1,
        "companion_agents": 1,
        "workflows": 1,
        "generators": 1,
        "tools": 1,
        "knowledge_bases": 1,
        "documents": 1,
        "ces_apps": 1,
    }

    mapping = MappingConfig(
        ces_app_map={
            "projects/dev-proj/locations/us/apps/ces-dev":
                ("projects/prod-proj/locations/us/apps/ces-dev")
        },
        secret_overrides={
            "projects/dev-proj/locations/us/tools/tool-billing": {
                "openApiSpec.authentication.apiKeyConfig.apiKey": "prod-secret"
            }
        },
    )

    # 2. Plan before import -> all CREATE
    plan1 = build_migration_plan(bundle, dst, mapping=mapping)
    assert all(a.operation == ActionOp.CREATE for a in plan1.actions)

    # 3. Import -> resolves new KB & Profile IDs, preserves Tool/Gen/CA IDs
    id_map = import_bundle(bundle, dst, publish_workflows=True, mapping=mapping)
    assert len(fake_store.published_workflows) == 1

    new_profile_name = id_map.resources[
        "projects/dev-proj/locations/us/conversationProfiles/prof-en-1"]
    new_profile = fake_store.resources[new_profile_name]
    haa = new_profile["humanAgentAssistantConfig"]["humanAgentSuggestionConfig"]
    assert (haa["companionAgent"] ==
            "projects/prod-proj/locations/us/companionAgents/ca-sample-en")
    assert haa["generators"] == [
        "projects/prod-proj/locations/us/generators/gen-coach-1"
    ]
    new_kb_name = id_map.resources[
        "projects/dev-proj/locations/us/knowledgeBases/kb-src-1"]
    assert haa["featureConfigs"][0]["queryConfig"]["knowledgeBaseQuerySource"][
        "knowledgeBases"] == [new_kb_name]
    assert (new_profile["notificationConfig"]["topic"] ==
            "projects/prod-proj/topics/aa-suggestions")

    # Tool secret override applied
    prod_tool = fake_store.resources[
        "projects/prod-proj/locations/us/tools/tool-billing"]
    assert (prod_tool["openApiSpec"]["authentication"]["apiKeyConfig"]["apiKey"]
            == "prod-secret")

    # CompanionAgent workflow spec & embedded guidance path rewritten to new WF ID
    new_wf_name = id_map.resources[
        "projects/dev-proj/locations/us/companionAgentWorkflows/wf-1"]
    prod_ca = fake_store.resources[
        "projects/prod-proj/locations/us/companionAgents/ca-sample-en"]
    assert prod_ca["companionAgentWorkflowSpecs"][0]["workflow"] == new_wf_name
    assert (new_wf_name in prod_ca["skillConfigs"][0]["guidanceSkillConfig"]
            ["overarchingGuidance"])

    # 4. Plan again -> all SKIP (zero drift!)
    plan2 = build_migration_plan(bundle, dst, mapping=mapping)
    assert all(a.operation == ActionOp.SKIP for a in plan2.actions)

    # 5. Mutate source profile & re-plan -> detects UPDATE on profile only
    fake_store.resources[
        "projects/dev-proj/locations/us/conversationProfiles/prof-en-1"][
            "languageCode"] = "fr-CA"
    bundle2 = export_bundle(src, profiles=["voice-companion-en"])
    plan3 = build_migration_plan(bundle2, dst, mapping=mapping)
    by_type = {a.resource_type.value: a for a in plan3.actions}
    assert by_type["profiles"].operation == ActionOp.UPDATE
    assert "languageCode" in by_type["profiles"].changed_fields
    assert by_type["companion_agents"].operation == ActionOp.SKIP

    # Apply update
    import_bundle(bundle2, dst, mapping=mapping)
    assert fake_store.resources[new_profile_name]["languageCode"] == "fr-CA"


def test_workflows_graceful_skip_when_target_not_allowlisted(
    fake_store: FakeCloudStore,) -> None:
    src = _make_client(fake_store, "dev-proj")
    # uat-proj is NOT in workflows_allowlisted_projects
    dst = _make_client(fake_store, "uat-proj")

    bundle = export_bundle(src, export_all=True)
    plan = build_migration_plan(bundle, dst)
    assert any(w.code == "TARGET_WORKFLOWS_UNAVAILABLE" for w in plan.warnings)
    wf_actions = [
        a for a in plan.actions if a.resource_type.value == "workflows"
    ]
    assert len(wf_actions) == 1
    assert wf_actions[0].operation == ActionOp.WARN

    id_map = import_bundle(bundle, dst)
    assert any(
        w["code"] == "TARGET_WORKFLOWS_UNAVAILABLE" for w in id_map.warnings)
    # Profile still created cleanly
    assert any(a["type"] == "profiles" and a["operation"] == "CREATE"
               for a in id_map.applied)


def test_cli_export_plan_import_diff(fake_store: FakeCloudStore, tmp_path: Path,
                                     capsys) -> None:

    def builder(
        project_id: str,
        location: str,
        auth_mode: str = "auto",
        quota_project: str | None = None,
    ) -> DialogflowRestClient:
        del auth_mode, quota_project
        return _make_client(fake_store, project_id, location)

    bundle_dir = tmp_path / "sample-bundle"
    assert (main(
        [
            "export",
            "--project",
            "dev-proj",
            "--location",
            "us",
            "--profile",
            "prof-en-1",
            "--out",
            str(bundle_dir),
        ],
        client_builder=builder,
    ) == 0)

    map_path = tmp_path / "map.json"
    assert (main(
        [
            "init-map",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            "prod-proj",
            "--out",
            str(map_path),
        ],
        client_builder=builder,
    ) == 0)
    assert map_path.exists()

    # Diff before import returns exit code 2 (drift exists)
    assert (main(
        [
            "diff",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            "prod-proj",
        ],
        client_builder=builder,
    ) == 2)

    state_path = tmp_path / "state.json"
    assert (main(
        [
            "import",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            "prod-proj",
            "--yes",
            "--state-out",
            str(state_path),
            "--json",
        ],
        client_builder=builder,
    ) == 0)
    state_data = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_data["target_project"] == "prod-proj"

    # Clear captured output and verify diff now exits 0
    capsys.readouterr()
    assert (main(
        [
            "diff",
            "--bundle",
            str(bundle_dir),
            "--target-project",
            "prod-proj",
        ],
        client_builder=builder,
    ) == 0)


def test_skip_conflict_policy(fake_store: FakeCloudStore,
                              tmp_path: Path) -> None:
    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")
    bundle = export_bundle(src, profiles=["prof-en-1"])
    save_bundle(bundle, tmp_path / "b.json")

    import_bundle(bundle, dst)
    fake_store.resources[
        "projects/dev-proj/locations/us/conversationProfiles/prof-en-1"][
            "languageCode"] = "es-ES"
    bundle2 = export_bundle(src, profiles=["prof-en-1"])
    plan = build_migration_plan(bundle2,
                                dst,
                                conflict_policy=ConflictPolicy.SKIP)
    assert all(a.operation == ActionOp.SKIP for a in plan.actions)


def test_nested_workflow_topological_export_import_and_publish(
    fake_store: FakeCloudStore,) -> None:
    fake_store.workflows_allowlisted_projects.add("prod-proj")
    child_name = ("projects/dev-proj/locations/us/companionAgentWorkflows/"
                  "wf-child-sub")
    parent_name = ("projects/dev-proj/locations/us/companionAgentWorkflows/"
                   "wf-aaa-parent")
    fake_store.resources[child_name] = {
        "name": child_name,
        "displayName": "Child Subflow",
        "rootStepId": "end",
        "steps": [{
            "id": "end",
            "type": "END_WORKFLOW"
        }],
    }
    fake_store.resources[parent_name] = {
        "name":
            parent_name,
        "displayName":
            "Parent Flow",
        "rootStepId":
            "call_child",
        "steps": [
            {
                "id": "call_child",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "workflow": child_name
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

    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")

    # Standalone --workflow export pulls child recursively despite
    # lexicographical parent ("wf-aaa-parent") < child ("wf-child-sub").
    bundle = export_bundle(src, workflows=["wf-aaa-parent"])
    wf_ids = [wf["name"].split("/")[-1] for wf in bundle.workflows]
    assert wf_ids == ["wf-child-sub", "wf-aaa-parent"]

    id_map = import_bundle(bundle, dst, publish_workflows=True)
    expected_child = ("projects/prod-proj/locations/us/"
                      "companionAgentWorkflows/wf-child-sub")
    expected_parent = ("projects/prod-proj/locations/us/"
                       "companionAgentWorkflows/wf-aaa-parent")
    assert id_map.resources[child_name] == expected_child
    assert id_map.resources[parent_name] == expected_parent
    assert fake_store.published_workflows == [expected_child, expected_parent]
    parent_dst = fake_store.resources[expected_parent]
    assert (parent_dst["steps"][0]["nestedWorkflow"]["workflow"] ==
            expected_child)


def test_standalone_selectors_and_create_new_collision(
    fake_store: FakeCloudStore,) -> None:
    fake_store.workflows_allowlisted_projects.add("prod-proj")
    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")

    bundle = export_bundle(
        src,
        companion_agents=["ca-sample-en"],
        generators=["gen-coach-1"],
        tools=["tool-billing"],
    )
    assert len(bundle.profiles) == 0
    assert len(bundle.companion_agents) == 1
    assert len(bundle.workflows) == 1
    assert len(bundle.generators) == 1
    assert len(bundle.tools) == 1

    import_bundle(bundle, dst, publish_workflows=True)
    id_map_copy = import_bundle(
        bundle,
        dst,
        conflict_policy=ConflictPolicy.CREATE_NEW,
    )
    created_targets = {e["target"] for e in id_map_copy.applied}
    assert ("projects/prod-proj/locations/us/tools/tool-billing-copy1"
            in created_targets)
    assert ("projects/prod-proj/locations/us/companionAgents/"
            "ca-sample-en-copy1" in created_targets)
    assert any(
        t.endswith("-copy1")
        for t in created_targets
        if "/workflows/" in t or "/companionAgentWorkflows/" in t)


def test_plan_fingerprint_and_drift_detection(fake_store: FakeCloudStore,
                                              tmp_path: Path) -> None:

    def builder(
        project_id: str,
        location: str,
        auth_mode: str = "auto",
        quota_project: str | None = None,
    ) -> DialogflowRestClient:
        del auth_mode, quota_project
        return _make_client(fake_store, project_id, location)

    bundle_path = tmp_path / "b.json"
    plan_path = tmp_path / "plan.json"
    src = _make_client(fake_store, "dev-proj")
    save_bundle(export_bundle(src, profiles=["prof-en-1"]), bundle_path)

    assert (main(
        [
            "plan",
            "--bundle",
            str(bundle_path),
            "--target-project",
            "prod-proj",
            "--out",
            str(plan_path),
        ],
        client_builder=builder,
    ) == 0)
    assert plan_path.exists()

    # Mutate target before import to trigger drift detection
    dst = _make_client(fake_store, "prod-proj")
    dst.create_tool({
        "displayName": "Unexpected Extra",
        "toolKey": "extra"
    },
                    tool_id="tool-billing")
    # CLI exits cleanly with code 1 when plan fingerprint mismatches target state
    rc = main(
        [
            "import",
            "--bundle",
            str(bundle_path),
            "--target-project",
            "prod-proj",
            "--plan-file",
            str(plan_path),
            "--yes",
        ],
        client_builder=builder,
    )
    assert rc == 1


def test_preserve_target_fields_and_add_missing_ces_tools(
    fake_store: FakeCloudStore,) -> None:
    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")

    # Seed an extra tool & toolset in source CES app and pre-seed target CES app
    src_app = "projects/dev-proj/locations/us/apps/ces-dev"
    dst_app = "projects/prod-proj/locations/us/apps/ces-dev"
    fake_store.resources[f"{src_app}/tools/t-existing"] = {
        "name": f"{src_app}/tools/t-existing",
        "displayName": "Existing Tool",
    }
    fake_store.resources[f"{src_app}/tools/t-missing"] = {
        "name": f"{src_app}/tools/t-missing",
        "displayName": "Missing Tool",
    }
    fake_store.resources[f"{src_app}/toolsets/ts-missing"] = {
        "name": f"{src_app}/toolsets/ts-missing",
        "displayName": "Missing Toolset",
    }
    fake_store.resources[dst_app] = {
        "name": dst_app,
        "displayName": "Sample CES Tools"
    }
    fake_store.resources[f"{dst_app}/tools/t-existing"] = {
        "name": f"{dst_app}/tools/t-existing",
        "displayName": "Existing Tool",
    }

    bundle = export_bundle(src, profiles=["prof-en-1"], include_ces_apps=True)
    mapping = MappingConfig(ces_app_map={src_app: dst_app})

    # First import with add_missing_tools adds missing CES tool + toolset
    id_map = import_bundle(bundle, dst, mapping=mapping, add_missing_tools=True)
    assert f"{dst_app}/tools/t-missing" in fake_store.resources
    assert f"{dst_app}/toolsets/ts-missing" in fake_store.resources
    assert any(e["type"] == "ces_tool" and e["operation"] == "CREATE"
               for e in id_map.applied)

    # Preserve target notification topic on update
    target_prof = next(k for k in fake_store.resources if k.startswith(
        "projects/prod-proj/locations/us/conversationProfiles/"))
    fake_store.resources[target_prof]["notificationConfig"] = {
        "topic": "projects/prod-proj/topics/prod-custom-topic",
        "messageFormat": "JSON",
    }
    # Modify languageCode in source so an update is triggered on matched profile
    fake_store.resources[
        "projects/dev-proj/locations/us/conversationProfiles/prof-en-1"][
            "languageCode"] = "es-ES"
    bundle2 = export_bundle(src, profiles=["prof-en-1"])
    import_bundle(
        bundle2,
        dst,
        mapping=mapping,
        preserve_target_fields=["notificationConfig.topic"],
    )
    updated_prof = fake_store.resources[target_prof]
    assert updated_prof["languageCode"] == "es-ES"
    assert (updated_prof["notificationConfig"]["topic"] ==
            "projects/prod-proj/topics/prod-custom-topic")


def test_ambiguous_match_decisions_and_create_new_display_suffix(
    fake_store: FakeCloudStore,) -> None:
    from agent_assist_migrator.models import ConflictDecision

    # Seed two profiles with identical displayName in target
    fake_store.resources[
        "projects/prod-proj/locations/us/conversationProfiles/dup-1"] = {
            "name":
                "projects/prod-proj/locations/us/conversationProfiles/dup-1",
            "displayName":
                "voice-companion-en",
        }
    fake_store.resources[
        "projects/prod-proj/locations/us/conversationProfiles/dup-2"] = {
            "name":
                "projects/prod-proj/locations/us/conversationProfiles/dup-2",
            "displayName":
                "voice-companion-en",
        }
    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")
    bundle = export_bundle(src, profiles=["prof-en-1"])

    plan_err = build_migration_plan(bundle, dst)
    assert plan_err.has_errors()
    assert any(w.code == "AMBIGUOUS_TARGET_MATCH" for w in plan_err.warnings)

    # Resolving via ignore_conflicts=True succeeds without error
    plan_ignored = build_migration_plan(bundle, dst, ignore_conflicts=True)
    assert not plan_ignored.has_errors()

    # Or bind explicitly via ConflictDecision
    prof_src = bundle.profiles[0]["name"]
    decisions = {
        prof_src:
            ConflictDecision(
                action="bind",
                target="projects/prod-proj/locations/us/"
                "conversationProfiles/dup-2",
            )
    }
    id_map = import_bundle(bundle, dst, decisions=decisions)
    assert id_map.resources[prof_src].endswith("/dup-2")

    # create-new on server-ID ConversationProfile suffixes duplicate displayName
    id_map_copy = import_bundle(
        bundle,
        dst,
        conflict_policy=ConflictPolicy.CREATE_NEW,
    )
    created_prof_name = id_map_copy.resources[prof_src]
    assert (fake_store.resources[created_prof_name]["displayName"] ==
            "voice-companion-en (copy 1)")


def test_ces_zip_rewrite_and_kb_document_overwrite(
    fake_store: FakeCloudStore,) -> None:
    import base64
    import io
    import zipfile

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr(
            "app.json",
            json.dumps({
                "webhook":
                    "projects/dev-proj/locations/us/apps/ces-dev/tools/t1"
            }),
        )
    src_app = "projects/dev-proj/locations/us/apps/ces-dev"
    fake_store.ces_exports[src_app] = base64.b64encode(
        zip_buf.getvalue()).decode("ascii")

    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")
    bundle = export_bundle(src, profiles=["prof-en-1"], include_ces_apps=True)
    import_bundle(bundle, dst)

    dst_app = fake_store.resources[
        "projects/prod-proj/locations/us/apps/ces-dev"]
    rewritten_bytes = base64.b64decode(dst_app["appContent"])
    with zipfile.ZipFile(io.BytesIO(rewritten_bytes), "r") as zf:
        inner = zf.read("app.json").decode("utf-8")
    assert "projects/prod-proj/locations/us/apps/ces-dev/tools/t1" in inner

    # Mutate KB document in source and confirm UPDATE overwrites target doc
    doc_key = next(k for k in fake_store.resources
                   if k.startswith("projects/dev-proj/") and "/documents/" in k)
    fake_store.resources[doc_key]["contentUri"] = "gs://dev-proj-kb/faq-v2.pdf"
    bundle2 = export_bundle(src, profiles=["prof-en-1"])
    id_map2 = import_bundle(bundle2, dst)
    assert any(e["type"] == "document" and e["operation"] == "UPDATE"
               for e in id_map2.applied)


def test_unpublished_skipped_child_and_cli_rollback(
    fake_store: FakeCloudStore,
    tmp_path: Path,
) -> None:
    fake_store.workflows_allowlisted_projects.add("prod-proj")
    child_name = ("projects/dev-proj/locations/us/companionAgentWorkflows/"
                  "wf-child-sub")
    parent_name = ("projects/dev-proj/locations/us/companionAgentWorkflows/"
                   "wf-parent-main")
    fake_store.resources[child_name] = {
        "name": child_name,
        "displayName": "Child Flow",
        "rootStepId": "end",
        "steps": [{
            "id": "end",
            "type": "END_WORKFLOW"
        }],
    }
    fake_store.resources[parent_name] = {
        "name":
            parent_name,
        "displayName":
            "Parent Flow",
        "rootStepId":
            "c",
        "steps": [
            {
                "id": "c",
                "type": "NESTED_WORKFLOW",
                "nestedWorkflow": {
                    "workflow": child_name
                },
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

    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")
    bundle = export_bundle(src, workflows=["wf-parent-main"])

    # Run 1: create child + parent only as draft (no publish)
    import_bundle(bundle, dst, publish_workflows=False)
    dst_child = ("projects/prod-proj/locations/us/companionAgentWorkflows/"
                 "wf-child-sub")
    assert dst_child not in fake_store.published_workflows

    # Run 2: child has zero drift (SKIP), yet --publish-workflows must still
    # publish child before parent!
    state_path = tmp_path / "state.json"
    import_bundle(bundle, dst, publish_workflows=True, state_out=state_path)
    assert dst_child in fake_store.published_workflows
    assert state_path.exists()

    # Rollback deletes all CREATEd resources recorded in a fresh import state
    bundle_single = export_bundle(src, tools=["tool-billing"])
    rb_state = tmp_path / "rb_state.json"
    import_bundle(bundle_single, dst, state_out=rb_state)
    dst_tool = "projects/prod-proj/locations/us/tools/tool-billing"
    assert dst_tool in fake_store.resources

    def builder(
        project_id: str,
        location: str,
        auth_mode: str = "auto",
        quota_project: str | None = None,
    ) -> DialogflowRestClient:
        del auth_mode, quota_project
        return _make_client(fake_store, project_id, location)

    assert main(
        ["rollback", "--state", str(rb_state), "--yes"],
        client_builder=builder) == 0
    assert dst_tool not in fake_store.resources


def test_ces_tool_patch_and_rollback_restore_updates(
    fake_store: FakeCloudStore,
    tmp_path: Path,
) -> None:
    src_app = "projects/dev-proj/locations/us/apps/ces-dev"
    dst_app = "projects/prod-proj/locations/us/apps/ces-dev"
    fake_store.resources[f"{src_app}/tools/t-patch"] = {
        "name": f"{src_app}/tools/t-patch",
        "displayName": "Patch Tool",
        "clientFunction": {
            "name": "patch_fn",
            "description": "Updated v2",
        },
    }
    fake_store.resources[dst_app] = {
        "name": dst_app,
        "displayName": "Sample CES Tools",
    }
    fake_store.resources[f"{dst_app}/tools/t-patch"] = {
        "name": f"{dst_app}/tools/t-patch",
        "displayName": "Patch Tool",
        "clientFunction": {
            "name": "patch_fn",
            "description": "Original v1",
        },
    }
    dst_prof = ("projects/prod-proj/locations/us/conversationProfiles/"
                "prof-existing")
    fake_store.resources[dst_prof] = {
        "name": dst_prof,
        "displayName": "voice-companion-en",
        "languageCode": "fr-CA",
    }

    src = _make_client(fake_store, "dev-proj")
    dst = _make_client(fake_store, "prod-proj")
    mapping = MappingConfig(ces_app_map={src_app: dst_app})
    bundle = export_bundle(src, profiles=["prof-en-1"], include_ces_apps=True)

    plan = build_migration_plan(bundle, dst, mapping=mapping)
    ces_act = next(
        a for a in plan.actions if a.resource_type == ResourceType.CES_APP)
    assert ces_act.operation == ActionOp.UPDATE
    assert ces_act.extra["updated_ces_tools"] == 1

    state_path = tmp_path / "restore_state.json"
    id_map = import_bundle(bundle, dst, mapping=mapping, state_out=state_path)
    assert (fake_store.resources[f"{dst_app}/tools/t-patch"]["clientFunction"]
            ["description"] == "Updated v2")
    assert fake_store.resources[dst_prof]["languageCode"] == "en-US"
    assert any(e["type"] == "ces_tool" and e["operation"] == "UPDATE" and
               isinstance(e.get("previous_payload"), dict)
               for e in id_map.applied)

    def builder(
        project_id: str,
        location: str,
        auth_mode: str = "auto",
        quota_project: str | None = None,
    ) -> DialogflowRestClient:
        del auth_mode, quota_project
        return _make_client(fake_store, project_id, location)

    assert main(
        ["rollback", "--state",
         str(state_path), "--restore-updates", "--yes"],
        client_builder=builder,
    ) == 0
    # Restored pre-patch values for both CES tool and ConversationProfile
    assert (fake_store.resources[f"{dst_app}/tools/t-patch"]["clientFunction"]
            ["description"] == "Original v1")
    assert fake_store.resources[dst_prof]["languageCode"] == "fr-CA"
    # Newly created downstream resources were deleted in reverse order
    assert ("projects/prod-proj/locations/us/tools/tool-billing"
            not in fake_store.resources)


def test_tool_patch_excludes_action_confirmation_and_kb_ignores_search_info(
    fake_store: FakeCloudStore,) -> None:
    from agent_assist_migrator.importer import _patch_resource

    captured_masks: list[list[str]] = []
    dst = _make_client(fake_store, "prod-proj")
    orig_patch = dst.patch_tool

    def spy_patch(name_or_id: str,
                  payload: dict,
                  update_mask: list[str] | None = None) -> dict:
        captured_masks.append(list(update_mask or []))
        return orig_patch(name_or_id, payload, update_mask=update_mask)

    dst.patch_tool = spy_patch  # type: ignore[method-assign]
    fake_store.resources["projects/prod-proj/locations/us/tools/t1"] = {
        "name": "projects/prod-proj/locations/us/tools/t1",
        "displayName": "T1",
    }
    _patch_resource(
        dst,
        ResourceType.TOOL,
        "projects/prod-proj/locations/us/tools/t1",
        {
            "displayName": "T1-new",
            "toolKey": "t1",
            "actionConfirmationRequirement": {
                "op": "REQUIRED"
            },
        },
    )
    assert captured_masks == [["displayName", "toolKey"]]

    # Verify extractiveSearchInfo on target KB Document does not cause UPDATE
    src = _make_client(fake_store, "dev-proj")
    doc_key = next(k for k in fake_store.resources
                   if k.startswith("projects/dev-proj/") and "/documents/" in k)
    fake_store.resources[
        "projects/prod-proj/locations/us/knowledgeBases/kb-dst"] = {
            "name": "projects/prod-proj/locations/us/knowledgeBases/kb-dst",
            "displayName": "Sample KB",
        }
    fake_store.resources[
        "projects/prod-proj/locations/us/knowledgeBases/kb-dst/documents/d1"] = {
            "name":
                "projects/prod-proj/locations/us/knowledgeBases/kb-dst/documents/d1",
            "displayName":
                "Sample FAQ",
            "mimeType":
                "text/plain",
            "knowledgeTypes": ["EXTRACTIVE_QA"],
            "contentUri":
                "gs://dev-proj-kb/faq.txt",
            "extractiveSearchInfo": {},
        }
    bundle = export_bundle(src, profiles=["prof-en-1"])
    id_map = import_bundle(bundle, dst)
    assert not any(e["type"] == "document" and e["operation"] == "UPDATE"
                   for e in id_map.applied)
    assert doc_key in fake_store.resources


def test_unpublished_workflow_draft_warning_and_etag_preserved_on_patch(
    fake_store: FakeCloudStore,
) -> None:
    fake_store.workflows_allowlisted_projects.add("prod-proj")
    dst = _make_client(fake_store, "prod-proj")

    wf_name = "projects/prod-proj/locations/us/companionAgentWorkflows/wf-1"
    live_wf = {
        "name": wf_name,
        "displayName": "Billing Flow",
        "description": "Live version",
        "etag": "etag-live-123",
        "rootStepId": "end",
        "steps": [{
            "id": "end",
            "type": "END_WORKFLOW"
        }],
    }
    draft_wf = dict(live_wf, description="Unpublished console draft")
    fake_store.resources[wf_name] = live_wf

    orig_get = dst.get_workflow

    def _mock_get_workflow(name_or_id: str,
                           version_type: str | None = None,
                           expand_nested_workflows: bool = False) -> dict:
        del expand_nested_workflows
        if version_type == "DRAFT":
            return dict(draft_wf)
        if version_type == "LIVE":
            return dict(live_wf)
        return orig_get(name_or_id)

    dst.get_workflow = _mock_get_workflow  # type: ignore[method-assign]

    bundle = ConfigBundle(
        workflows=[{
            "name": wf_name,
            "displayName": "Billing Flow",
            "description": "New desired description",
            "rootStepId": "end",
            "steps": [{
                "id": "end",
                "type": "END_WORKFLOW"
            }],
        }])
    bundle.manifest.source_project = "prod-proj"
    bundle.manifest.source_location = "us"

    plan = build_migration_plan(bundle, dst)
    assert any(w.code == "UNPUBLISHED_WORKFLOW_DRAFT" for w in plan.warnings)

    captured: dict[str, Any] = {}
    orig_patch = dst.patch_workflow

    def _spy_patch(name_or_id: str,
                   payload: dict[str, Any],
                   update_mask: list[str] | None = None) -> dict[str, Any]:
        captured["payload"] = dict(payload)
        captured["update_mask"] = list(update_mask or [])
        return orig_patch(name_or_id, payload, update_mask=update_mask)

    dst.patch_workflow = _spy_patch  # type: ignore[method-assign]
    import_bundle(bundle, dst)
    assert captured["payload"].get("etag") == "etag-live-123"
    assert "etag" not in captured["update_mask"]
