"""Topological importer for migrating bundles into a target GCP project."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from agent_assist_migrator.bundle import save_id_map
from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.models import (
    ConfigBundle,
    ConflictDecision,
    ConflictPolicy,
    ID_PRESERVING_TYPES,
    IdMap,
    IMPORT_ORDER,
    MappingConfig,
    ResourceType,
)
from agent_assist_migrator.planner import (
    ordered_items_for_type,
    plan_ces_child_sync,
    resolve_effective_policy,
    TargetInventory,
)
from agent_assist_migrator.rewriter import (
    apply_preserve_target_fields,
    canonicalize_for_diff,
    clear_unresolved_references,
    compute_update_mask,
    diff_canonical_resources,
    diff_dicts,
    get_display_name,
    get_resource_id,
    get_resource_location,
    resolve_non_colliding_id,
    rewrite_ces_app_content_zip,
    rewrite_resource_payload,
    strip_read_only_fields,
    strip_unsupported_profile_features,
)


def _create_resource(
    client: DialogflowRestClient,
    rtype: ResourceType,
    payload: dict[str, Any],
    source_item: dict[str, Any],
    preserve_ids: bool,
    chosen_id: Optional[str] = None,
    app_content_b64: Optional[str] = None,
) -> dict[str, Any]:
    """Dispatches resource creation to the appropriate REST endpoint."""
    src_id = (chosen_id if chosen_id is not None else
              (get_resource_id(source_item) if preserve_ids else None))
    if rtype == ResourceType.KNOWLEDGE_BASE:
        return client.create_knowledge_base(payload)
    if rtype == ResourceType.TOOL:
        return client.create_tool(payload, tool_id=src_id or None)
    if rtype == ResourceType.CES_APP:
        ces_loc = get_resource_location(source_item.get("name", ""))
        ces_client = (client if not ces_loc or ces_loc == client.location else
                      client.for_scope(client.project_id, ces_loc))
        content = (app_content_b64 if app_content_b64 is not None else
                   source_item.get("appContent", ""))
        return ces_client.import_ces_app(
            app_content_b64=content,
            display_name=payload.get("displayName"),
            app_id=src_id or None,
        )
    if rtype == ResourceType.COMPANION_AGENT_WORKFLOW:
        return client.create_workflow(payload, workflow_id=src_id or None)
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
    etag: Optional[str] = None,
) -> dict[str, Any]:
    """Dispatches resource PATCH with an explicit Google FieldMask."""
    mask = [m for m in compute_update_mask(payload) if m != "etag"]
    patch_body = dict(payload)
    if etag:
        patch_body["etag"] = etag
    if rtype == ResourceType.KNOWLEDGE_BASE:
        return client.patch_knowledge_base(target_name,
                                           patch_body,
                                           update_mask=mask)
    if rtype == ResourceType.TOOL:
        # Dialogflow rejects actionConfirmationRequirement in Tool updateMask.
        tool_mask = [m for m in mask if m != "actionConfirmationRequirement"]
        return client.patch_tool(target_name, patch_body, update_mask=tool_mask)
    if rtype == ResourceType.COMPANION_AGENT_WORKFLOW:
        return client.patch_workflow(target_name, patch_body, update_mask=mask)
    if rtype == ResourceType.GENERATOR:
        return client.patch_generator(target_name, patch_body, update_mask=mask)
    if rtype == ResourceType.COMPANION_AGENT:
        return client.patch_companion_agent(target_name,
                                            patch_body,
                                            update_mask=mask)
    if rtype == ResourceType.CONVERSATION_PROFILE:
        # Dialogflow rejects timeZone in ConversationProfile updateMask.
        profile_mask = [m for m in mask if m != "timeZone"]
        return client.patch_conversation_profile(target_name,
                                                 patch_body,
                                                 update_mask=profile_mask)
    raise ValueError(f"PATCH not supported for resource type: {rtype}")


def _flush_state(id_map: IdMap, state_out: Optional[Path]) -> None:
    """Persists ``id_map`` incrementally if ``state_out`` is configured."""
    if state_out is not None:
        save_id_map(id_map, state_out)


def _ensure_workflow_live(client: DialogflowRestClient, wf_name: str) -> None:
    """Publishes a skipped workflow if it has no live published version yet."""
    try:
        versions = client.list_workflow_versions(wf_name)
    except ApiError as err:
        if err.status_code in (404, 405, 501):
            return
        raise
    if not any(v.get("live") is True for v in versions):
        client.publish_workflow(wf_name)


def _sync_knowledge_base_documents(
    client: DialogflowRestClient,
    src_docs: list[dict[str, Any]],
    target_kb_name: str,
    src_project: str,
    src_location: str,
    mapping: MappingConfig,
    id_map: IdMap,
    conflict_policy: ConflictPolicy,
    state_out: Optional[Path] = None,
) -> None:
    """Creates missing Documents and overwrites changed ones on UPDATE."""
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
        existing = (by_display.get(doc_display)
                    if conflict_policy != ConflictPolicy.CREATE_NEW and
                    doc_display else None)
        if existing is not None:
            existing_name = existing.get("name", "")
            if src_doc_name and existing_name:
                id_map.resources[src_doc_name] = existing_name
            desired_norm = canonicalize_for_diff(
                doc_payload,
                src_project=client.project_id,
                src_location=client.location,
                dst_project=client.project_id,
                dst_location=client.location,
            )
            existing_norm = canonicalize_for_diff(
                existing,
                src_project=client.project_id,
                src_location=client.location,
                dst_project=client.project_id,
                dst_location=client.location,
            )
            if (conflict_policy == ConflictPolicy.UPDATE and
                    diff_dicts(desired_norm, existing_norm) and existing_name):
                prev_snapshot = strip_read_only_fields(existing)
                client.delete_document(target_kb_name, existing_name)
                created_doc = client.create_document(target_kb_name,
                                                     doc_payload)
                target_doc_name = created_doc.get("name", "")
                if src_doc_name and target_doc_name:
                    id_map.resources[src_doc_name] = target_doc_name
                id_map.applied.append({
                    "type": "document",
                    "operation": "UPDATE",
                    "source": src_doc_name,
                    "target": target_doc_name,
                    "display_name": doc_display,
                    "previous_payload": prev_snapshot,
                })
                _flush_state(id_map, state_out)
                continue

            id_map.applied.append({
                "type": "document",
                "operation": "SKIP",
                "source": src_doc_name,
                "target": existing_name,
                "display_name": doc_display,
            })
            continue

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
        _flush_state(id_map, state_out)


def _sync_ces_children(
    client: DialogflowRestClient,
    source_app: dict[str, Any],
    target_app_name: str,
    src_project: str,
    src_location: str,
    mapping: MappingConfig,
    id_map: IdMap,
    *,
    add_missing_tools: bool,
    conflict_policy: ConflictPolicy,
    state_out: Optional[Path] = None,
) -> bool:
    """Creates missing CES tools/toolsets and PATCHes drifted ones."""
    diff = plan_ces_child_sync(
        source_app,
        target_app_name,
        client,
        src_project=src_project,
        src_location=src_location,
        id_map=id_map.resources,
        mapping=mapping,
    )
    missing_tools = diff.missing_tools if add_missing_tools else []
    missing_toolsets = diff.missing_toolsets if add_missing_tools else []
    update_tools = (diff.update_tools
                    if conflict_policy == ConflictPolicy.UPDATE else [])
    update_toolsets = (diff.update_toolsets
                       if conflict_policy == ConflictPolicy.UPDATE else [])
    if not (missing_tools or missing_toolsets or update_tools or
            update_toolsets):
        return False

    loc = get_resource_location(target_app_name) or client.location
    ces_client = (client if loc == client.location else client.for_scope(
        client.project_id, loc))

    for kind, items, create_fn in [
        ("ces_tool", missing_tools, lambda p, cid: ces_client.create_ces_tool(
            target_app_name, p, tool_id=cid)),
        ("ces_toolset", missing_toolsets, lambda p, cid: ces_client.
         create_ces_toolset(target_app_name, p, toolset_id=cid)),
    ]:
        for child in items:
            cid = get_resource_id(child) or None
            c_payload = rewrite_resource_payload(
                child,
                src_project=src_project,
                src_location=src_location,
                dst_project=client.project_id,
                dst_location=loc,
                id_map=id_map.resources,
                mapping=mapping,
                strip_readonly=True,
            )
            created = create_fn(c_payload, cid)
            src_c = child.get("name", "")
            tgt_c = created.get("name", "")
            if src_c and tgt_c:
                id_map.resources[src_c] = tgt_c
            id_map.applied.append({
                "type": kind,
                "operation": "CREATE",
                "source": src_c,
                "target": tgt_c,
                "display_name": get_display_name(child),
            })
            _flush_state(id_map, state_out)

    for kind, triples, patch_fn in [
        ("ces_tool", update_tools, ces_client.patch_ces_tool),
        ("ces_toolset", update_toolsets, ces_client.patch_ces_toolset),
    ]:
        for src_child, existing_child, desired_payload in triples:
            tgt_name = existing_child.get("name", "")
            if not tgt_name:
                continue
            prev_snapshot = strip_read_only_fields(existing_child)
            updated = patch_fn(
                tgt_name,
                desired_payload,
                update_mask=compute_update_mask(desired_payload),
            )
            final_name = updated.get("name", tgt_name)
            src_c = src_child.get("name", "")
            if src_c and final_name:
                id_map.resources[src_c] = final_name
            id_map.applied.append({
                "type": kind,
                "operation": "UPDATE",
                "source": src_c,
                "target": final_name,
                "display_name": get_display_name(src_child),
                "previous_payload": prev_snapshot,
            })
            _flush_state(id_map, state_out)
    return True


def import_bundle(
    bundle: ConfigBundle,
    target_client: DialogflowRestClient,
    conflict_policy: ConflictPolicy = ConflictPolicy.UPDATE,
    preserve_ids: bool = True,
    publish_workflows: bool = False,
    strip_unsupported_features: bool = False,
    mapping: Optional[MappingConfig] = None,
    inventory: Optional[TargetInventory] = None,
    allow_unresolved_refs: bool = False,
    preserve_target_fields: Optional[list[str]] = None,
    add_missing_tools: bool = False,
    decisions: Optional[dict[str, ConflictDecision]] = None,
    ignore_conflicts: bool = False,
    state_out: Optional[Path] = None,
) -> IdMap:
    """Imports a ``ConfigBundle`` into a target project/location.

    Resources are applied in topological dependency order so downstream
    references resolve to actual target resource names.

    Args:
        bundle: Bundle to import.
        target_client: Authenticated REST client for destination project.
        conflict_policy: Handling for existing resources in target.
        preserve_ids: Whether to preserve resource IDs for supported types.
        publish_workflows: If True, publishes imported/updated
            CompanionAgentWorkflows via ``:publish`` (children before parents).
        strip_unsupported_features: Omit non-portable profile features.
        mapping: Optional environment mapping overrides.
        inventory: Optional pre-fetched target inventory.
        allow_unresolved_refs: Clear unresolved external refs/``{@TOOL}`` tags.
        preserve_target_fields: Field dot-paths preserved from target on update.
        add_missing_tools: Add missing tools/toolsets into existing CES apps.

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

    items_by_type = {
        rtype: ordered_items_for_type(bundle, rtype) for rtype in IMPORT_ORDER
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

    existing_ids_by_type: dict[ResourceType, set[str]] = {
        rt: {
            get_resource_id(c)
            for c in target_inv.by_type.get(rt, [])
            if get_resource_id(c)
        } for rt in IMPORT_ORDER
    }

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
            eff_policy, dec = resolve_effective_policy(src_name,
                                                       conflict_policy,
                                                       decisions)

            existing = None
            if eff_policy != ConflictPolicy.CREATE_NEW:
                existing = target_inv.find_match(
                    rtype,
                    item,
                    target_project=dst_project,
                    target_location=dst_location,
                    mapping=mapping,
                    preserve_ids=preserve_ids,
                    decision=dec,
                    ignore_conflicts=ignore_conflicts,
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
            if allow_unresolved_refs:
                cleared = clear_unresolved_references(
                    payload,
                    src_project=src_project,
                    dst_project=dst_project,
                    mapping=mapping,
                )
                if cleared:
                    id_map.warnings.append({
                        "code":
                            "UNRESOLVED_REFS_CLEARED",
                        "message": (f"Cleared {len(cleared)} unresolved ref(s) "
                                    f"from '{display}'."),
                    })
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

                if eff_policy == ConflictPolicy.SKIP:
                    id_map.applied.append({
                        "type": rtype.value,
                        "operation": "SKIP",
                        "source": src_name,
                        "target": target_name,
                        "display_name": display,
                    })
                    if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                            publish_workflows and target_name):
                        _ensure_workflow_live(target_client, target_name)
                    if rtype == ResourceType.KNOWLEDGE_BASE:
                        _sync_knowledge_base_documents(
                            target_client,
                            kb_docs_by_name.get(src_name, []),
                            target_name,
                            src_project,
                            src_location,
                            mapping,
                            id_map,
                            eff_policy,
                            state_out=state_out,
                        )
                    _flush_state(id_map, state_out)
                    continue

                if rtype == ResourceType.CES_APP:
                    ces_updated = _sync_ces_children(
                        target_client,
                        item,
                        target_name,
                        src_project,
                        src_location,
                        mapping,
                        id_map,
                        add_missing_tools=add_missing_tools,
                        conflict_policy=eff_policy,
                        state_out=state_out,
                    )
                    id_map.applied.append({
                        "type": rtype.value,
                        "operation": "UPDATE" if ces_updated else "SKIP",
                        "source": src_name,
                        "target": target_name,
                        "display_name": display,
                    })
                    _flush_state(id_map, state_out)
                    continue

                existing_for_diff = existing
                if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                        target_name and "steps" not in existing):
                    existing_for_diff = target_client.get_workflow(target_name)

                if preserve_target_fields:
                    apply_preserve_target_fields(payload, existing_for_diff,
                                                 preserve_target_fields)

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
                if not diff_canonical_resources(desired_norm, existing_norm):
                    id_map.applied.append({
                        "type": rtype.value,
                        "operation": "SKIP",
                        "source": src_name,
                        "target": target_name,
                        "display_name": display,
                    })
                    if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                            publish_workflows and target_name):
                        _ensure_workflow_live(target_client, target_name)
                    _flush_state(id_map, state_out)
                else:
                    try:
                        prev_snapshot = strip_read_only_fields(
                            existing_for_diff)
                        wf_etag = (existing_for_diff.get("etag")
                                   if rtype ==
                                   ResourceType.COMPANION_AGENT_WORKFLOW else
                                   None)
                        updated = _patch_resource(
                            target_client,
                            rtype,
                            target_name,
                            payload,
                            etag=wf_etag,
                        )
                        target_name = updated.get("name", target_name)
                        if src_name and target_name:
                            id_map.resources[src_name] = target_name
                        id_map.applied.append({
                            "type": rtype.value,
                            "operation": "UPDATE",
                            "source": src_name,
                            "target": target_name,
                            "display_name": display,
                            "previous_payload": prev_snapshot,
                        })
                        if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                                publish_workflows and target_name):
                            target_client.publish_workflow(target_name)
                        _flush_state(id_map, state_out)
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
                        eff_policy,
                        state_out=state_out,
                    )
            else:
                chosen_id: Optional[str] = None
                src_id = get_resource_id(item)
                if preserve_ids and src_id and (rtype in ID_PRESERVING_TYPES or
                                                rtype == ResourceType.CES_APP):
                    chosen_id = (resolve_non_colliding_id(
                        src_id, existing_ids_by_type[rtype]) if eff_policy
                                 == ConflictPolicy.CREATE_NEW else src_id)
                    existing_ids_by_type[rtype].add(chosen_id)
                elif (eff_policy == ConflictPolicy.CREATE_NEW and
                      rtype in (ResourceType.CONVERSATION_PROFILE,
                                ResourceType.KNOWLEDGE_BASE) and
                      not ignore_conflicts and "displayName" in payload):
                    existing_names = {
                        (c.get("displayName") or "").strip()
                        for c in target_inv.by_type.get(rtype, [])
                    }
                    base_dn = str(payload["displayName"]).strip()
                    if base_dn in existing_names:
                        copy_idx = 1
                        while f"{base_dn} (copy {copy_idx})" in existing_names:
                            copy_idx += 1
                        payload["displayName"] = f"{base_dn} (copy {copy_idx})"

                rewritten_zip_b64: Optional[str] = None
                if rtype == ResourceType.CES_APP:
                    ces_loc = get_resource_location(src_name) or dst_location
                    rewritten_zip_b64, _ = rewrite_ces_app_content_zip(
                        item.get("appContent", ""),
                        src_project=src_project,
                        src_location=src_location,
                        dst_project=dst_project,
                        dst_location=ces_loc,
                        id_map=id_map.resources,
                        mapping=mapping,
                    )

                created = _create_resource(
                    target_client,
                    rtype,
                    payload,
                    item,
                    preserve_ids=preserve_ids,
                    chosen_id=chosen_id,
                    app_content_b64=rewritten_zip_b64,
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
                        eff_policy,
                        state_out=state_out,
                    )
                if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                        publish_workflows and target_name):
                    target_client.publish_workflow(target_name)
                _flush_state(id_map, state_out)

    return id_map


def _scoped_ces_client(
    target_client: DialogflowRestClient,
    resource_name: str,
) -> DialogflowRestClient:
    """Returns a client scoped to the CES resource's region."""
    loc = get_resource_location(resource_name) or target_client.location
    if loc == target_client.location:
        return target_client
    return target_client.for_scope(target_client.project_id, loc)


def _delete_created_entry(
    rtype_val: str,
    target: str,
    target_client: DialogflowRestClient,
) -> bool:
    """Deletes one CREATEd resource recorded in an ``IdMap`` entry."""
    if rtype_val == ResourceType.CONVERSATION_PROFILE.value:
        target_client.delete_conversation_profile(target)
    elif rtype_val == ResourceType.COMPANION_AGENT.value:
        target_client.delete_companion_agent(target)
    elif rtype_val == ResourceType.GENERATOR.value:
        target_client.delete_generator(target)
    elif rtype_val == ResourceType.COMPANION_AGENT_WORKFLOW.value:
        target_client.delete_workflow(target, force=True)
    elif rtype_val == ResourceType.CES_APP.value:
        _scoped_ces_client(target_client, target).delete_ces_app(target)
    elif rtype_val == "ces_tool":
        _scoped_ces_client(target_client, target).delete_ces_tool(target)
    elif rtype_val == "ces_toolset":
        _scoped_ces_client(target_client, target).delete_ces_toolset(target)
    elif rtype_val == ResourceType.TOOL.value:
        target_client.delete_tool(target)
    elif rtype_val == ResourceType.KNOWLEDGE_BASE.value:
        target_client.delete_knowledge_base(target, force=True)
    elif rtype_val == "document":
        kb_name = target.split("/documents/")[0]
        target_client.delete_document(kb_name, target)
    else:
        return False
    return True


def _restore_updated_entry(
    rtype_val: str,
    target: str,
    prev_payload: dict[str, Any],
    target_client: DialogflowRestClient,
) -> bool:
    """Restores one UPDATEd resource to its pre-patch ``previous_payload``."""
    if rtype_val == "document":
        kb_name = target.split("/documents/")[0]
        try:
            target_client.delete_document(kb_name, target)
        except ApiError as err:
            if not err.is_not_found():
                raise
        target_client.create_document(kb_name, prev_payload)
        return True
    if rtype_val == "ces_tool":
        _scoped_ces_client(target_client, target).patch_ces_tool(
            target,
            prev_payload,
            update_mask=compute_update_mask(prev_payload),
        )
        return True
    if rtype_val == "ces_toolset":
        _scoped_ces_client(target_client, target).patch_ces_toolset(
            target,
            prev_payload,
            update_mask=compute_update_mask(prev_payload),
        )
        return True
    try:
        rtype = ResourceType(rtype_val)
    except ValueError:
        return False
    if rtype == ResourceType.CES_APP:
        return False
    _patch_resource(target_client, rtype, target, prev_payload)
    return True


def rollback_from_id_map(
    id_map: IdMap,
    target_client: DialogflowRestClient,
    restore_updates: bool = False,
) -> list[str]:
    """Rolls back ``CREATE``d (and optionally ``UPDATE``d) resources.

    Args:
        id_map: Execution report loaded from ``state.json``.
        target_client: Authenticated client for the target project.
        restore_updates: When True, also PATCHes/recreates ``UPDATE``d
            resources back to their recorded ``previous_payload`` snapshots.

    Returns:
        Target resource names deleted or restored, in reverse execution order.
    """
    rolled_back: list[str] = []
    for entry in reversed(id_map.applied):
        op = entry.get("operation")
        rtype_val = str(entry.get("type", ""))
        target = str(entry.get("target", ""))
        if not target:
            continue
        if op == "CREATE":
            try:
                if _delete_created_entry(rtype_val, target, target_client):
                    rolled_back.append(target)
            except ApiError as err:
                if not err.is_not_found():
                    raise
        elif restore_updates and op == "UPDATE":
            prev_payload = entry.get("previous_payload")
            if isinstance(prev_payload, dict) and _restore_updated_entry(
                    rtype_val, target, prev_payload, target_client):
                rolled_back.append(target)
    return rolled_back
