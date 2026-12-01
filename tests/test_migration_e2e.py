"""End-to-end tests for export, plan, import, idempotency, diff, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from agent_assist_migrator.bundle import save_bundle
from agent_assist_migrator.cli import main
from agent_assist_migrator.client import DialogflowRestClient
from agent_assist_migrator.crawler import export_bundle
from agent_assist_migrator.importer import import_bundle
from agent_assist_migrator.models import (
    ActionOp,
    ConflictPolicy,
    MappingConfig,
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
