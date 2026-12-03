"""Tests for reference rewriting, secret expansion, and preflight checks."""

from __future__ import annotations

from agent_assist_migrator.models import (
    BundleManifest,
    ConfigBundle,
    KnowledgeBaseEntry,
    MappingConfig,
)
from agent_assist_migrator.rewriter import (
    canonicalize_for_diff,
    detect_preflight_warnings,
    diff_canonical_resources,
    diff_dicts,
    extract_ces_app_names,
    extract_external_references,
    rewrite_reference_string,
    rewrite_resource_payload,
    strip_unsupported_profile_features,
)


def test_rewrite_reference_string_precedence(monkeypatch) -> None:
    monkeypatch.setenv("PROD_URL", "https://prod.example.com")
    mapping = MappingConfig(
        resource_map={
            "projects/dev/topics/t1": "projects/prod/topics/t1-override",
        },
        ces_app_map={
            "projects/dev/locations/us/apps/app-dev":
                ("projects/prod/locations/us/apps/app-prod"),
        },
        string_replacements={
            "https://dev.example.com": "${PROD_URL}",
        },
    )
    id_map = {
        "projects/dev/locations/us/companionAgents/ca-1": (
            "projects/prod/locations/northamerica-northeast1/companionAgents/ca-1"
        ),
    }

    assert (rewrite_reference_string(
        "projects/dev/topics/t1",
        "dev",
        "us",
        "prod",
        "northamerica-northeast1",
        id_map=id_map,
        mapping=mapping,
    ) == "projects/prod/topics/t1-override")
    assert (rewrite_reference_string(
        "projects/dev/locations/us/companionAgents/ca-1",
        "dev",
        "us",
        "prod",
        "northamerica-northeast1",
        id_map=id_map,
        mapping=mapping,
    ) == "projects/prod/locations/northamerica-northeast1/companionAgents/ca-1")
    assert (rewrite_reference_string(
        "projects/dev/locations/us/apps/app-dev/tools/lookup",
        "dev",
        "us",
        "prod",
        "northamerica-northeast1",
        id_map=id_map,
        mapping=mapping,
    ) == "projects/prod/locations/us/apps/app-prod/tools/lookup")
    assert (rewrite_reference_string(
        "https://dev.example.com/hook",
        "dev",
        "us",
        "prod",
        "northamerica-northeast1",
        id_map=id_map,
        mapping=mapping,
    ) == "https://prod.example.com/hook")


def test_rewrite_resource_payload_strips_readonly_and_injects_secret(
    monkeypatch,) -> None:
    monkeypatch.setenv("MY_API_KEY", "super-secret-value")
    tool = {
        "name": "projects/dev/locations/us/tools/t1",
        "createTime": "2026-01-01T00:00:00Z",
        "updateTime": "2026-01-02T00:00:00Z",
        "displayName": "My Tool",
        "openApiSpec": {
            "serviceDirectoryConfig": {
                "service":
                    "projects/dev/locations/us/namespaces/ns/services/svc"
            },
            "authentication": {
                "apiKeyConfig": {
                    "keyName": "x-key",
                    "apiKey": ""
                }
            },
        },
    }
    mapping = MappingConfig(
        secret_overrides={
            "projects/dev/locations/us/tools/t1": {
                "openApiSpec.authentication.apiKeyConfig.apiKey":
                    "${MY_API_KEY}"
            }
        })

    rewritten = rewrite_resource_payload(
        tool,
        src_project="dev",
        src_location="us",
        dst_project="prod",
        dst_location="northamerica-northeast1",
        mapping=mapping,
    )

    assert "name" not in rewritten
    assert "createTime" not in rewritten
    assert "updateTime" not in rewritten
    assert (
        rewritten["openApiSpec"]["serviceDirectoryConfig"]["service"] ==
        "projects/prod/locations/northamerica-northeast1/namespaces/ns/services/svc"
    )
    assert (rewritten["openApiSpec"]["authentication"]["apiKeyConfig"]["apiKey"]
            == "super-secret-value")


def test_detect_preflight_warnings_and_external_refs() -> None:
    bundle = ConfigBundle(
        manifest=BundleManifest(
            source_project="dev-proj",
            source_location="us",
            workflows_status="unavailable",
        ),
        tools=[{
            "name": "projects/dev-proj/locations/us/tools/t1",
            "openApiSpec": {
                "authentication": {
                    "bearerTokenConfig": {
                        "token": ""
                    }
                }
            },
        }],
        knowledge_bases=[
            KnowledgeBaseEntry(
                knowledge_base={
                    "name": "projects/dev-proj/locations/us/knowledgeBases/kb1",
                    "displayName": "KB",
                },
                documents=[{
                    "name":
                        "projects/dev-proj/locations/us/knowledgeBases/kb1/documents/d1",
                    "contentUri":
                        "gs://dev-proj-bucket/doc.pdf",
                }],
            )
        ],
        profiles=[{
            "name": "projects/dev-proj/locations/us/conversationProfiles/p1",
            "notificationConfig": {
                "topic": "projects/dev-proj/topics/aa-events"
            },
        }],
    )

    refs = extract_external_references(
        bundle,
        target_project="prod-proj",
        target_location="northamerica-northeast1")
    kinds = {r.kind for r in refs}
    assert {"gcs_uri", "pubsub_topic"}.issubset(kinds)

    warnings = detect_preflight_warnings(
        bundle,
        target_project="prod-proj",
        target_location="northamerica-northeast1")
    codes = {w.code for w in warnings}
    assert "REDACTED_SECRET" in codes
    assert "SOURCE_GCS_URI" in codes
    gcs_warn = next(w for w in warnings if w.code == "SOURCE_GCS_URI")
    assert "gcloud storage cp" in gcs_warn.message
    assert "gs://prod-proj-bucket/doc.pdf" in gcs_warn.message
    assert "UNMAPPED_EXTERNAL_REF" in codes
    assert "WORKFLOWS_UNAVAILABLE_ON_SOURCE" in codes


def test_extract_ces_app_names_and_diff_dicts() -> None:
    obj = {
        "cesToolSpecs": [{
            "cesTool": "projects/p/locations/us/apps/a1/tools/t1"
        }],
        "toolsetTools": [{
            "toolset": "projects/p/locations/us/apps/a2/toolsets/ts1"
        }],
    }
    assert extract_ces_app_names(obj) == [
        "projects/p/locations/us/apps/a1",
        "projects/p/locations/us/apps/a2",
    ]

    assert diff_dicts(
        {
            "a": 1,
            "b": {
                "x": 10,
                "y": 20
            }
        },
        {
            "a": 1,
            "b": {
                "x": 10,
                "y": 99
            }
        },
    ) == ["b.y"]


def test_strip_unsupported_features_and_bundled_ces_warning_suppression(
) -> None:
    bundle = ConfigBundle(
        manifest=BundleManifest(source_project="dev-proj",
                                source_location="global"),
        ces_apps=[{
            "name": "projects/dev-proj/locations/us/apps/app1"
        }],
        companion_agents=[{
            "name":
                "projects/dev-proj/locations/global/companionAgents/ca1",
            "cesToolSpecs": [{
                "cesTool": "projects/dev-proj/locations/us/apps/app1/tools/t1"
            }],
        }],
        profiles=[{
            "name":
                "projects/dev-proj/locations/global/conversationProfiles/p1",
            "humanAgentAssistantConfig": {
                "humanAgentSuggestionConfig": {
                    "featureConfigs": [
                        {
                            "suggestionFeature": {
                                "type": "SPELL_GRAMMAR_CORRECTION"
                            }
                        },
                        {
                            "suggestionFeature": {
                                "type": "KNOWLEDGE_ASSIST"
                            }
                        },
                    ]
                }
            },
        }],
    )
    warnings = detect_preflight_warnings(bundle,
                                         target_project="prod-proj",
                                         target_location="global")
    codes = [w.code for w in warnings]
    assert "UNMAPPED_EXTERNAL_REF" not in codes
    assert "UNSUPPORTED_SUGGESTION_FEATURE" in codes

    removed = strip_unsupported_profile_features(bundle.profiles[0])
    assert removed == ["SPELL_GRAMMAR_CORRECTION"]
    kept = bundle.profiles[0]["humanAgentAssistantConfig"][
        "humanAgentSuggestionConfig"]["featureConfigs"]
    assert len(kept) == 1
    assert kept[0]["suggestionFeature"]["type"] == "KNOWLEDGE_ASSIST"


def test_canonicalize_for_diff_normalizes_project_number() -> None:
    prof = {
        "name": "projects/prod-proj/locations/global/conversationProfiles/p1",
        "projectNumber": "999999999",
        "automatedAgentConfig": {
            "agent": "projects/999999999/locations/us/apps/app-1"
        },
    }
    norm = canonicalize_for_diff(
        prof,
        src_project="prod-proj",
        src_location="global",
        dst_project="prod-proj",
        dst_location="global",
        project_number="999999999",
    )
    assert "projectNumber" not in norm
    assert (norm["automatedAgentConfig"]["agent"] ==
            "projects/prod-proj/locations/us/apps/app-1")


def test_strict_refs_and_allow_unresolved_refs() -> None:
    from agent_assist_migrator.rewriter import clear_unresolved_references

    bundle = ConfigBundle(
        manifest=BundleManifest(source_project="dev-proj",
                                source_location="global"),
        workflows=[{
            "name":
                "projects/dev-proj/locations/global/companionAgentWorkflows/w1",
            "displayName":
                "Strict Check Flow",
            "steps": [{
                "id":
                    "s1",
                "actions": [{
                    "actionDescription":
                        "Call {@TOOL: projects/dev-proj/locations/us/apps/a1/tools/t1}"
                }],
            }],
        }],
    )
    warnings = detect_preflight_warnings(
        bundle,
        target_project="prod-proj",
        target_location="global",
        strict_refs=True,
    )
    assert any(w.severity == "error" for w in warnings)

    payload = {
        "steps": [{
            "actions": [{
                "actionDescription":
                    "Call {@TOOL: projects/dev-proj/locations/us/apps/a1/tools/t1}",
                "tool":
                    "projects/dev-proj/locations/us/apps/a1/tools/t1",
            }]
        }]
    }
    cleared = clear_unresolved_references(payload, "dev-proj", "prod-proj")
    assert len(cleared) == 2
    assert "{@TOOL:" not in payload["steps"][0]["actions"][0][
        "actionDescription"]
    assert "tool" not in payload["steps"][0]["actions"][0]


def test_strip_read_only_fields_preserves_nested_variable_name() -> None:
    wf = {
        "name":
            "projects/dev/locations/global/companionAgentWorkflows/w1",
        "createTime":
            "2026-01-01T00:00:00Z",
        "steps": [{
            "id":
                "collect",
            "type":
                "INFORMATION_COLLECTION",
            "actions": [{
                "humanAgentAction": {
                    "informationCollectionAction": {
                        "variables": [{
                            "name": "account_id",
                            "stringType": {},
                        }]
                    }
                }
            }],
        }],
    }
    rewritten = rewrite_resource_payload(wf, "dev", "global", "prod", "global")
    assert "name" not in rewritten
    assert "createTime" not in rewritten
    var_name = rewritten["steps"][0]["actions"][0]["humanAgentAction"][
        "informationCollectionAction"]["variables"][0]["name"]
    assert var_name == "account_id"


def test_ces_nested_agent_tool_and_legacy_tool_warnings() -> None:
    import base64
    import io
    import json
    import zipfile

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr(
            "tools/legacy.json",
            json.dumps({"openApiTool": {
                "name": "legacy_api"
            }}),
        )
    bundle = ConfigBundle(
        manifest=BundleManifest(source_project="dev-proj",
                                source_location="global"),
        tools=[{
            "name": "projects/dev-proj/locations/global/tools/t-conn",
            "connectorSpec": {
                "name": "projects/dev-proj/locations/global/connections/c1"
            },
        }],
        ces_apps=[{
            "name":
                "projects/dev-proj/locations/us/apps/a1",
            "appContent":
                base64.b64encode(zbuf.getvalue()).decode("ascii"),
            "tools": [{
                "name": "projects/dev-proj/locations/us/apps/a1/tools/ag1",
                "agentTool": {
                    "agent": "sub-agent"
                },
            }],
        }],
    )
    warnings = detect_preflight_warnings(bundle, "prod-proj", "global")
    codes = {w.code for w in warnings}
    assert "CES_NESTED_AGENT_TOOL" in codes
    assert "CES_LEGACY_TOOL_TYPE" in codes


def test_diff_canonical_resources_ignores_default_shared_silent_thinking(
) -> None:
    desired = {
        "agentCoachingContext": {
            "version": "2.5",
            "overarchingGuidance": "Assist concisely.",
        }
    }
    server_default = {
        "agentCoachingContext": {
            "version":
                "2.5",
            "overarchingGuidance":
                "Assist concisely.",
            "sharedSilentThinking":
                "For instruction {{instruction_id}}, think carefully.",
        }
    }
    custom_target = {
        "agentCoachingContext": {
            "version": "2.5",
            "overarchingGuidance": "Assist concisely.",
            "sharedSilentThinking": "Custom thinking prompt.",
        }
    }
    assert diff_canonical_resources(desired, server_default) == []
    assert diff_canonical_resources(desired, custom_target) == [
        "agentCoachingContext.sharedSilentThinking"
    ]


def test_secret_manager_service_dir_and_dlp_template_preflight() -> None:
    import base64
    import io
    import json
    import zipfile

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr(
            "tools/knowledge_api.json",
            json.dumps({
                "openApiTool": {
                    "name": "knowledge_api",
                    "apiAuthentication": {
                        "apiKeyConfig": {
                            "apiKeySecretVersion":
                                "projects/dev-proj/secrets/api-key/versions/latest"
                        }
                    },
                    "serviceDirectoryConfig": {
                        "service":
                            "projects/dev-proj/locations/us/namespaces/ns1/services/svc1"
                    },
                }
            }),
        )

    bundle = ConfigBundle(
        manifest=BundleManifest(source_project="dev-proj",
                                source_location="us"),
        profiles=[{
            "name":
                "projects/dev-proj/locations/us/conversationProfiles/p1",
            "securitySettings":
                "projects/dev-proj/locations/us/securitySettings/sec1",
            "inspectTemplate":
                "projects/dev-proj/locations/us/inspectTemplates/dlp-insp",
        }],
        ces_apps=[{
            "name": "projects/dev-proj/locations/us/apps/app1",
            "appContent": base64.b64encode(zbuf.getvalue()).decode("ascii"),
        }],
    )

    refs = extract_external_references(
        bundle,
        target_project="prod-proj",
        target_location="northamerica-northeast1",
    )
    by_kind = {r.kind: r for r in refs}
    assert "secret_version" in by_kind
    assert "secret" not in by_kind
    assert (by_kind["secret_version"].suggested_target ==
            "projects/prod-proj/secrets/api-key/versions/latest")
    assert "service_directory" in by_kind
    assert "inspect_template" in by_kind

    warnings = detect_preflight_warnings(
        bundle,
        target_project="prod-proj",
        target_location="northamerica-northeast1",
    )
    codes = {w.code for w in warnings}
    assert {
        "SECRET_MANAGER_IAM_CHECK",
        "SERVICE_DIRECTORY_IAM_CHECK",
        "DLP_TEMPLATE_CHECK",
    }.issubset(codes)
