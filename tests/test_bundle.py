"""Tests for bundle save/load (directory & single JSON) and init-map."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from agent_assist_migrator.bundle import (
    generate_mapping_template,
    load_bundle,
    save_bundle,
)
from agent_assist_migrator.models import (
    BundleManifest,
    ConfigBundle,
    KnowledgeBaseEntry,
)


def _sample_bundle() -> ConfigBundle:
    return ConfigBundle(
        manifest=BundleManifest(
            schema_version="1.0",
            source_project="dev-proj",
            source_location="northamerica-northeast1",
            exported_at="2026-12-01T00:00:00Z",
            root_profiles=[
                "projects/dev-proj/locations/northamerica-northeast1/conversationProfiles/p1"
            ],
            counts={
                "profiles": 1,
                "tools": 1
            },
            workflows_status="exported",
        ),
        knowledge_bases=[
            KnowledgeBaseEntry(
                knowledge_base={
                    "name":
                        "projects/dev-proj/locations/northamerica-northeast1/knowledgeBases/kb1",
                    "displayName":
                        "Pilot KB",
                },
                documents=[{
                    "name":
                        "projects/dev-proj/locations/northamerica-northeast1/knowledgeBases/kb1/documents/d1",
                    "displayName":
                        "FAQ",
                }],
            )
        ],
        tools=[{
            "name":
                "projects/dev-proj/locations/northamerica-northeast1/tools/tool1",
            "displayName":
                "Lookup",
            "openApiSpec": {
                "authentication": {
                    "apiKeyConfig": {
                        "apiKey": ""
                    }
                }
            },
        }],
        workflows=[{
            "name":
                "projects/dev-proj/locations/northamerica-northeast1/companionAgentWorkflows/wf1",
            "display_name":
                "Triage",
        }],
        generators=[{
            "name":
                "projects/dev-proj/locations/northamerica-northeast1/generators/g1",
            "description":
                "Coach",
        }],
        companion_agents=[{
            "name":
                "projects/dev-proj/locations/northamerica-northeast1/companionAgents/ca1",
            "displayName":
                "Companion",
            "cesToolSpecs": [{
                "cesTool":
                    "projects/dev-proj/locations/northamerica-northeast1/apps/ces1/tools/t"
            }],
        }],
        profiles=[{
            "name":
                "projects/dev-proj/locations/northamerica-northeast1/conversationProfiles/p1",
            "displayName":
                "Voice EN",
            "notificationConfig": {
                "topic": "projects/dev-proj/topics/aa-topic"
            },
        }],
    )


def test_directory_bundle_roundtrip(tmp_path: Path) -> None:
    bundle = _sample_bundle()
    out_dir = tmp_path / "bundle_dir"
    save_bundle(bundle, out_dir)
    loaded = load_bundle(out_dir)

    assert loaded.manifest.source_project == "dev-proj"
    assert len(loaded.profiles) == 1
    assert len(loaded.companion_agents) == 1
    assert len(loaded.workflows) == 1
    assert len(loaded.generators) == 1
    assert len(loaded.tools) == 1
    assert len(loaded.knowledge_bases) == 1
    assert len(loaded.knowledge_bases[0].documents) == 1


def test_single_file_bundle_roundtrip(tmp_path: Path) -> None:
    bundle = _sample_bundle()
    out_file = tmp_path / "bundle.json"
    save_bundle(bundle, out_file)
    loaded = load_bundle(out_file)

    assert loaded.manifest.source_location == "northamerica-northeast1"
    assert loaded.profiles[0]["displayName"] == "Voice EN"


def test_generate_mapping_template() -> None:
    bundle = _sample_bundle()
    tpl = generate_mapping_template(
        bundle,
        target_project="prod-proj",
        target_location="northamerica-northeast1",
    )
    assert (tpl["resource_map"]["projects/dev-proj/topics/aa-topic"] ==
            "projects/prod-proj/topics/aa-topic")
    assert (tpl["ces_app_map"]
            ["projects/dev-proj/locations/northamerica-northeast1/apps/ces1"] ==
            "projects/prod-proj/locations/northamerica-northeast1/apps/ces1")
    tool_key = "projects/dev-proj/locations/northamerica-northeast1/tools/tool1"
    assert tool_key in tpl["secret_overrides"]


def test_save_bundle_directory_replaces_stale_files(tmp_path: Path) -> None:
    bundle = _sample_bundle()
    out_dir = tmp_path / "bundle_dir"
    save_bundle(bundle, out_dir)
    save_bundle(bundle, out_dir)
    reloaded = load_bundle(out_dir)
    assert len(reloaded.profiles) == len(bundle.profiles)
    assert len(reloaded.tools) == len(bundle.tools)


def test_load_bundle_from_git_ref_and_subpath(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"],
                   cwd=repo,
                   check=True)
    subprocess.run(["git", "config", "user.name", "Test User"],
                   cwd=repo,
                   check=True)

    b1 = _sample_bundle()
    b1.profiles[0]["displayName"] = "Voice EN v1"
    save_bundle(b1, repo / "bundles" / "prod")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=repo, check=True)

    b2 = _sample_bundle()
    b2.profiles[0]["displayName"] = "Voice EN v2"
    save_bundle(b2, repo / "bundles" / "prod")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v2"], cwd=repo, check=True)

    loaded_v1 = load_bundle("git:HEAD~1:bundles/prod", repo_dir=repo)
    assert loaded_v1.profiles[0]["displayName"] == "Voice EN v1"
    loaded_v2 = load_bundle("git:HEAD:bundles/prod", repo_dir=repo)
    assert loaded_v2.profiles[0]["displayName"] == "Voice EN v2"

    with pytest.raises(ValueError, match="Path traversal"):
        load_bundle("git:HEAD:../outside", repo_dir=repo)
    with pytest.raises(ValueError, match="does not resolve to a commit"):
        load_bundle("git:nonexistent_ref_xyz:bundles/prod", repo_dir=repo)
