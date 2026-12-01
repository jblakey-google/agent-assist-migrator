"""Topological importer for migrating bundles into a target GCP project."""

from __future__ import annotations

from typing import Any, Optional

from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.models import (
    ConfigBundle,
    ConflictPolicy,
    IdMap,
    IMPORT_ORDER,
    MappingConfig,
    ResourceType,
)
from agent_assist_migrator.planner import TargetInventory
from agent_assist_migrator.rewriter import (
    canonicalize_for_diff,
    compute_update_mask,
    diff_dicts,
    get_display_name,
    get_resource_id,
    get_resource_location,
    rewrite_resource_payload,
    strip_unsupported_profile_features,
)


def _create_resource(
    client: DialogflowRestClient,
    rtype: ResourceType,
    payload: dict[str, Any],
    source_item: dict[str, Any],
    preserve_ids: bool,
) -> dict[str, Any]:
    """Dispatches resource creation to the appropriate REST endpoint."""
    src_id = get_resource_id(source_item) if preserve_ids else None
    if rtype == ResourceType.KNOWLEDGE_BASE:
        return client.create_knowledge_base(payload)
    if rtype == ResourceType.TOOL:
        return client.create_tool(payload, tool_id=src_id or None)
    if rtype == ResourceType.CES_APP:
        ces_loc = get_resource_location(source_item.get("name", ""))
        ces_client = (client if not ces_loc or ces_loc == client.location else
                      client.for_scope(client.project_id, ces_loc))
        return ces_client.import_ces_app(
            app_content_b64=source_item.get("appContent", ""),
            display_name=payload.get("displayName"),
            app_id=src_id or None,
        )
    if rtype == ResourceType.COMPANION_AGENT_WORKFLOW:
        return client.create_workflow(payload)
    if rtype == ResourceType.GENERATOR:
        return client.create_generator(payload, generator_id=src_id or None)
    if rtype == ResourceType.COMPANION_AGENT:
        return client.create_companion_agent(payload,
                                             companion_agent_id=src_id or None)
    if rtype == ResourceType.CONVERSATION_PROFILE:
        return client.create_conversation_profile(payload)
    raise ValueError(f"Unsupported resource type: {rtype}")


def _patch_resource(
    client: DialogflowRestClient,
    rtype: ResourceType,
    target_name: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Dispatches resource PATCH with an explicit Google FieldMask."""
    mask = compute_update_mask(payload)
    if rtype == ResourceType.KNOWLEDGE_BASE:
        return client.patch_knowledge_base(target_name,
                                           payload,
                                           update_mask=mask)
    if rtype == ResourceType.TOOL:
        return client.patch_tool(target_name, payload, update_mask=mask)
    if rtype == ResourceType.COMPANION_AGENT_WORKFLOW:
        return client.patch_workflow(target_name, payload, update_mask=mask)
    if rtype == ResourceType.GENERATOR:
        return client.patch_generator(target_name, payload, update_mask=mask)
    if rtype == ResourceType.COMPANION_AGENT:
        return client.patch_companion_agent(target_name,
                                            payload,
                                            update_mask=mask)
    if rtype == ResourceType.CONVERSATION_PROFILE:
        # Dialogflow rejects timeZone in ConversationProfile updateMask.
        profile_mask = [m for m in mask if m != "timeZone"]
        return client.patch_conversation_profile(target_name,
                                                 payload,
                                                 update_mask=profile_mask)
    raise ValueError(f"PATCH not supported for resource type: {rtype}")


def _sync_knowledge_base_documents(
    client: DialogflowRestClient,
    src_docs: list[dict[str, Any]],
    target_kb_name: str,
    src_project: str,
    src_location: str,
    mapping: MappingConfig,
    id_map: IdMap,
    conflict_policy: ConflictPolicy,
) -> None:
    """Creates missing Documents inside a newly created or matched KB."""
    if not src_docs:
        return
    existing_docs = client.list_documents(target_kb_name)
    by_display = {
        (d.get("displayName") or "").strip(): d
        for d in existing_docs
        if (d.get("displayName") or "").strip()
    }
    for doc in src_docs:
        src_doc_name = doc.get("name", "")
        doc_display = (doc.get("displayName") or "").strip()
        existing = (by_display.get(doc_display)
                    if conflict_policy != ConflictPolicy.CREATE_NEW and
                    doc_display else None)
        if existing is not None:
            if src_doc_name and existing.get("name"):
                id_map.resources[src_doc_name] = existing["name"]
            id_map.applied.append({
                "type": "document",
                "operation": "SKIP",
                "source": src_doc_name,
                "target": existing.get("name", ""),
                "display_name": doc_display,
            })
            continue

        doc_payload = rewrite_resource_payload(
            doc,
            src_project=src_project,
            src_location=src_location,
            dst_project=client.project_id,
            dst_location=client.location,
            id_map=id_map.resources,
            mapping=mapping,
            strip_readonly=True,
        )
        created_doc = client.create_document(target_kb_name, doc_payload)
        target_doc_name = created_doc.get("name", "")
        if src_doc_name and target_doc_name:
            id_map.resources[src_doc_name] = target_doc_name
        id_map.applied.append({
            "type": "document",
            "operation": "CREATE",
            "source": src_doc_name,
            "target": target_doc_name,
            "display_name": doc_display,
        })


def import_bundle(
    bundle: ConfigBundle,
    target_client: DialogflowRestClient,
    conflict_policy: ConflictPolicy = ConflictPolicy.UPDATE,
    preserve_ids: bool = True,
    publish_workflows: bool = False,
    strip_unsupported_features: bool = False,
    mapping: Optional[MappingConfig] = None,
    inventory: Optional[TargetInventory] = None,
) -> IdMap:
    """Imports a ``ConfigBundle`` into a target project/location.

    Resources are applied in topological dependency order so downstream
    references resolve to actual target resource names.

    Args:
        bundle: Bundle to import.
        target_client: Authenticated REST client for destination project.
        conflict_policy: Handling for existing resources in target.
        preserve_ids: Whether to preserve resource IDs for supported types
            (Tools, Generators, CompanionAgents).
        publish_workflows: If True, publishes imported/updated
            CompanionAgentWorkflows via ``:publish``.
        mapping: Optional environment mapping overrides.
        inventory: Optional pre-fetched target inventory.

    Returns:
        An ``IdMap`` recording every source->target mapping and applied action.
    """
    mapping = mapping or MappingConfig()
    src_project = bundle.manifest.source_project
    src_location = bundle.manifest.source_location
    dst_project = target_client.project_id
    dst_location = target_client.location

    kb_docs_by_name = {
        e.knowledge_base.get("name", ""): e.documents
        for e in bundle.knowledge_bases
    }

    items_by_type: dict[ResourceType, list[dict[str, Any]]] = {
        ResourceType.KNOWLEDGE_BASE: [
            e.knowledge_base for e in bundle.knowledge_bases
        ],
        ResourceType.TOOL: bundle.tools,
        ResourceType.CES_APP: bundle.ces_apps,
        ResourceType.COMPANION_AGENT_WORKFLOW: bundle.workflows,
        ResourceType.GENERATOR: bundle.generators,
        ResourceType.COMPANION_AGENT: bundle.companion_agents,
        ResourceType.CONVERSATION_PROFILE: bundle.profiles,
    }
    needed_types = {rtype for rtype, items in items_by_type.items() if items}
    ces_locations = {
        get_resource_location(a.get("name", "")) or dst_location
        for a in bundle.ces_apps
    }
    target_inv = inventory or TargetInventory.fetch(
        target_client,
        needed_types=needed_types,
        ces_locations=ces_locations or None,
    )

    id_map = IdMap(
        source_project=src_project,
        source_location=src_location,
        target_project=dst_project,
        target_location=dst_location,
    )

    for rtype in IMPORT_ORDER:
        items = items_by_type[rtype]
        if not items:
            continue

        if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                not target_inv.workflows_available):
            id_map.warnings.append({
                "code":
                    "TARGET_WORKFLOWS_UNAVAILABLE",
                "message": (f"Skipped {len(items)} workflow(s): target "
                            f"'{target_client.parent}' is not allowlisted for "
                            "companionAgentWorkflows."),
            })
            continue

        for item in items:
            src_name = item.get("name", "")
            display = get_display_name(item)

            existing = None
            if conflict_policy != ConflictPolicy.CREATE_NEW:
                existing = target_inv.find_match(
                    rtype,
                    item,
                    target_project=dst_project,
                    target_location=dst_location,
                    mapping=mapping,
                    preserve_ids=preserve_ids,
                )

            payload = rewrite_resource_payload(
                item,
                src_project=src_project,
                src_location=src_location,
                dst_project=dst_project,
                dst_location=dst_location,
                id_map=id_map.resources,
                mapping=mapping,
                strip_readonly=True,
            )
            if (strip_unsupported_features and
                    rtype == ResourceType.CONVERSATION_PROFILE):
                removed = strip_unsupported_profile_features(payload)
                if removed:
                    removed_str = ", ".join(removed)
                    id_map.warnings.append({
                        "code":
                            "STRIPPED_UNSUPPORTED_FEATURES",
                        "message": (f"Omitted {removed_str} from profile "
                                    f"'{display}'."),
                    })

            if existing is not None:
                target_name = existing.get("name", "")
                if src_name and target_name:
                    id_map.resources[src_name] = target_name

                if (conflict_policy == ConflictPolicy.SKIP or
                        rtype == ResourceType.CES_APP):
                    id_map.applied.append({
                        "type": rtype.value,
                        "operation": "SKIP",
                        "source": src_name,
                        "target": target_name,
                        "display_name": display,
                    })
                    if rtype == ResourceType.KNOWLEDGE_BASE:
                        _sync_knowledge_base_documents(
                            target_client,
                            kb_docs_by_name.get(src_name, []),
                            target_name,
                            src_project,
                            src_location,
                            mapping,
                            id_map,
                            conflict_policy,
                        )
                    continue

                existing_for_diff = existing
                if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                        target_name and "steps" not in existing):
                    existing_for_diff = target_client.get_workflow(target_name)

                desired_norm = canonicalize_for_diff(
                    payload,
                    src_project=dst_project,
                    src_location=dst_location,
                    dst_project=dst_project,
                    dst_location=dst_location,
                    project_number=target_inv.project_number,
                )
                existing_norm = canonicalize_for_diff(
                    existing_for_diff,
                    src_project=dst_project,
                    src_location=dst_location,
                    dst_project=dst_project,
                    dst_location=dst_location,
                    project_number=target_inv.project_number,
                )
                if not diff_dicts(desired_norm, existing_norm):
                    id_map.applied.append({
                        "type": rtype.value,
                        "operation": "SKIP",
                        "source": src_name,
                        "target": target_name,
                        "display_name": display,
                    })
                else:
                    try:
                        updated = _patch_resource(target_client, rtype,
                                                  target_name, payload)
                        target_name = updated.get("name", target_name)
                        if src_name and target_name:
                            id_map.resources[src_name] = target_name
                        id_map.applied.append({
                            "type": rtype.value,
                            "operation": "UPDATE",
                            "source": src_name,
                            "target": target_name,
                            "display_name": display,
                        })
                        if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                                publish_workflows and target_name):
                            target_client.publish_workflow(target_name)
                    except ApiError as err:
                        if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                                err.status_code in (404, 405, 501)):
                            id_map.warnings.append({
                                "code":
                                    "WORKFLOW_PATCH_UNSUPPORTED",
                                "message":
                                    (f"Could not PATCH workflow '{display}': "
                                     f"{err}"),
                            })
                        else:
                            raise

                if rtype == ResourceType.KNOWLEDGE_BASE:
                    _sync_knowledge_base_documents(
                        target_client,
                        kb_docs_by_name.get(src_name, []),
                        target_name,
                        src_project,
                        src_location,
                        mapping,
                        id_map,
                        conflict_policy,
                    )
            else:
                created = _create_resource(
                    target_client,
                    rtype,
                    payload,
                    item,
                    preserve_ids=preserve_ids,
                )
                target_name = created.get("name", "")
                if src_name and target_name:
                    id_map.resources[src_name] = target_name
                id_map.applied.append({
                    "type": rtype.value,
                    "operation": "CREATE",
                    "source": src_name,
                    "target": target_name,
                    "display_name": display,
                })
                if rtype == ResourceType.KNOWLEDGE_BASE and target_name:
                    _sync_knowledge_base_documents(
                        target_client,
                        kb_docs_by_name.get(src_name, []),
                        target_name,
                        src_project,
                        src_location,
                        mapping,
                        id_map,
                        conflict_policy,
                    )
                if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                        publish_workflows and target_name):
                    target_client.publish_workflow(target_name)

    return id_map
