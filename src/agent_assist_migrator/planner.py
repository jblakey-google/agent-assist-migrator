"""Planning and semantic diffing against a live target environment."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Optional

from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.models import (
    ActionOp,
    BundleWarning,
    ConfigBundle,
    ConflictDecision,
    ConflictPolicy,
    ID_PRESERVING_TYPES,
    IMPORT_ORDER,
    MappingConfig,
    MigrationPlan,
    PlannedAction,
    ResourceType,
)
from agent_assist_migrator.rewriter import (
    apply_preserve_target_fields,
    canonicalize_for_diff,
    clear_unresolved_references,
    detect_preflight_warnings,
    detect_residual_references,
    diff_canonical_resources,
    diff_dicts,
    get_display_name,
    get_resource_id,
    get_resource_location,
    resolve_non_colliding_id,
    rewrite_resource_payload,
    sort_workflows_topologically,
    strip_unsupported_profile_features,
)

_COLLECTION_NAMES: dict[ResourceType, str] = {
    ResourceType.KNOWLEDGE_BASE: "knowledgeBases",
    ResourceType.TOOL: "tools",
    ResourceType.CES_APP: "apps",
    ResourceType.COMPANION_AGENT_WORKFLOW: "companionAgentWorkflows",
    ResourceType.GENERATOR: "generators",
    ResourceType.COMPANION_AGENT: "companionAgents",
    ResourceType.CONVERSATION_PROFILE: "conversationProfiles",
}


@dataclass
class TargetInventory:
    """Snapshot of existing resources in the destination project/location."""

    by_type: dict[ResourceType, list[dict[str,
                                          Any]]] = field(default_factory=dict)
    workflows_available: bool = True
    project_number: Optional[str] = None

    @classmethod
    def fetch(
        cls,
        client: DialogflowRestClient,
        needed_types: Optional[set[ResourceType]] = None,
        ces_locations: Optional[set[str]] = None,
    ) -> "TargetInventory":
        """Fetches existing resources from the target project/location."""
        inv = cls()

        def _need(rtype: ResourceType) -> bool:
            return needed_types is None or rtype in needed_types

        if _need(ResourceType.KNOWLEDGE_BASE):
            inv.by_type[ResourceType.KNOWLEDGE_BASE] = (
                client.list_knowledge_bases())
        if _need(ResourceType.TOOL):
            inv.by_type[ResourceType.TOOL] = client.list_tools()
        if _need(ResourceType.GENERATOR):
            inv.by_type[ResourceType.GENERATOR] = client.list_generators()
        if _need(ResourceType.COMPANION_AGENT):
            inv.by_type[ResourceType.COMPANION_AGENT] = (
                client.list_companion_agents())
        if _need(ResourceType.CONVERSATION_PROFILE):
            inv.by_type[ResourceType.CONVERSATION_PROFILE] = (
                client.list_conversation_profiles())
        if _need(ResourceType.CES_APP):
            ces_apps: list[dict[str, Any]] = []
            locs = ces_locations or {client.location}
            for loc in sorted(locs):
                scoped = (client if loc == client.location else
                          client.for_scope(client.project_id, loc))
                try:
                    ces_apps.extend(scoped.list_ces_apps())
                except ApiError:
                    pass
            inv.by_type[ResourceType.CES_APP] = ces_apps
        if _need(ResourceType.COMPANION_AGENT_WORKFLOW):
            try:
                inv.by_type[ResourceType.COMPANION_AGENT_WORKFLOW] = (
                    client.list_workflows())
            except ApiError as err:
                if err.is_unimplemented():
                    inv.workflows_available = False
                    inv.by_type[ResourceType.COMPANION_AGENT_WORKFLOW] = []
                else:
                    raise

        for prof in inv.by_type.get(ResourceType.CONVERSATION_PROFILE, []):
            num = prof.get("projectNumber")
            if isinstance(num, str) and num:
                inv.project_number = num
                break
        if not inv.project_number:
            inv.project_number = client.get_project_number()
        return inv

    def find_matches(
        self,
        resource_type: ResourceType,
        source_resource: dict[str, Any],
        target_project: str,
        target_location: str,
        mapping: Optional[MappingConfig] = None,
        preserve_ids: bool = True,
        decision: Optional[ConflictDecision] = None,
    ) -> list[dict[str, Any]]:
        """Returns all matching target candidates (0, 1, or ambiguous >1)."""
        candidates = self.by_type.get(resource_type, [])
        src_name = source_resource.get("name", "")

        # 0. Per-resource decision explicit bind target
        if decision and decision.target:
            for cand in candidates:
                if cand.get("name") == decision.target:
                    return [cand]

        # 1. Explicit resource_map target name
        if mapping and src_name in mapping.resource_map:
            mapped_name = mapping.resource_map[src_name]
            for cand in candidates:
                if cand.get("name") == mapped_name:
                    return [cand]

        # 2. CES app map
        if resource_type == ResourceType.CES_APP and mapping:
            if src_name in mapping.ces_app_map:
                mapped_app = mapping.ces_app_map[src_name]
                for cand in candidates:
                    if cand.get("name") == mapped_app:
                        return [cand]

        # 3. ID-preserving resources matched by exact ID
        src_id = get_resource_id(source_resource)
        if preserve_ids and resource_type in ID_PRESERVING_TYPES and src_id:
            collection = _COLLECTION_NAMES[resource_type]
            expected = (
                f"projects/{target_project}/locations/{target_location}/"
                f"{collection}/{src_id}")
            for cand in candidates:
                if cand.get("name") == expected:
                    return [cand]

        # 4. Match by displayName / display_name
        display = (source_resource.get("displayName") or
                   source_resource.get("display_name") or "").strip()
        if display:
            matches = [
                cand for cand in candidates
                if (cand.get("displayName") or cand.get("display_name") or ""
                   ).strip() == display
            ]
            if matches:
                return matches

        # 5. Generators have no displayName; match by ID or description
        if resource_type == ResourceType.GENERATOR:
            if src_id:
                for cand in candidates:
                    if get_resource_id(cand) == src_id:
                        return [cand]
            desc = (source_resource.get("description") or "").strip()
            if desc:
                matches = [
                    cand for cand in candidates
                    if (cand.get("description") or "").strip() == desc
                ]
                if matches:
                    return matches

        return []

    def find_match(
        self,
        resource_type: ResourceType,
        source_resource: dict[str, Any],
        target_project: str,
        target_location: str,
        mapping: Optional[MappingConfig] = None,
        preserve_ids: bool = True,
        decision: Optional[ConflictDecision] = None,
        ignore_conflicts: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Returns matching target resource (first if ``ignore_conflicts``)."""
        matches = self.find_matches(
            resource_type,
            source_resource,
            target_project=target_project,
            target_location=target_location,
            mapping=mapping,
            preserve_ids=preserve_ids,
            decision=decision,
        )
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 and ignore_conflicts:
            return matches[0]
        return None


def resolve_effective_policy(
    src_name: str,
    default_policy: ConflictPolicy,
    decisions: Optional[dict[str, ConflictDecision]] = None,
) -> tuple[ConflictPolicy, Optional[ConflictDecision]]:
    """Resolves per-resource conflict policy with Gabe-doc aliases."""
    dec = (decisions or {}).get(src_name)
    if dec is None:
        return default_policy, None
    norm = dec.action.strip().lower().replace("_", "-")
    if norm in ("overwrite", "update", "bind"):
        return ConflictPolicy.UPDATE, dec
    if norm in ("reuse", "skip"):
        return ConflictPolicy.SKIP, dec
    if norm == "create-new":
        return ConflictPolicy.CREATE_NEW, dec
    return default_policy, dec


def ordered_items_for_type(bundle: ConfigBundle,
                           resource_type: ResourceType) -> list[dict[str, Any]]:
    """Returns bundle resources in deterministic dependency order."""
    mapping: dict[ResourceType, list[dict[str, Any]]] = {
        ResourceType.KNOWLEDGE_BASE: [
            e.knowledge_base for e in bundle.knowledge_bases
        ],
        ResourceType.TOOL:
            bundle.tools,
        ResourceType.CES_APP:
            bundle.ces_apps,
        ResourceType.COMPANION_AGENT_WORKFLOW:
            sort_workflows_topologically(bundle.workflows),
        ResourceType.GENERATOR:
            bundle.generators,
        ResourceType.COMPANION_AGENT:
            bundle.companion_agents,
        ResourceType.CONVERSATION_PROFILE:
            bundle.profiles,
    }
    return mapping[resource_type]


@dataclass
class CesChildDiff:
    """Planned CES child tool/toolset additions and PATCH updates."""

    missing_tools: list[dict[str, Any]] = field(default_factory=list)
    missing_toolsets: list[dict[str, Any]] = field(default_factory=list)
    update_tools: list[tuple[dict[str, Any], dict[str, Any],
                             dict[str, Any]]] = field(default_factory=list)
    update_toolsets: list[tuple[dict[str, Any], dict[str, Any],
                                dict[str, Any]]] = field(default_factory=list)


def _match_ces_children(
    src_items: list[dict[str, Any]],
    existing_items: list[dict[str, Any]],
    *,
    src_project: str,
    src_location: str,
    dst_project: str,
    dst_location: str,
    id_map: dict[str, str],
    mapping: MappingConfig,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any],
                                            dict[str, Any]]]]:
    """Partitions CES tools or toolsets into (missing, drifted_updates)."""
    by_id = {
        get_resource_id(e): e for e in existing_items if get_resource_id(e)
    }
    by_name = {
        (e.get("displayName") or "").strip(): e
        for e in existing_items
        if (e.get("displayName") or "").strip()
    }
    missing: list[dict[str, Any]] = []
    updates: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for item in src_items:
        sid = get_resource_id(item)
        dn = (item.get("displayName") or "").strip()
        match = by_id.get(sid) or (by_name.get(dn) if dn else None)
        if match is None:
            missing.append(item)
            continue
        desired = rewrite_resource_payload(
            item,
            src_project=src_project,
            src_location=src_location,
            dst_project=dst_project,
            dst_location=dst_location,
            id_map=id_map,
            mapping=mapping,
            strip_readonly=True,
        )
        d_norm = canonicalize_for_diff(
            desired,
            src_project=dst_project,
            src_location=dst_location,
            dst_project=dst_project,
            dst_location=dst_location,
        )
        e_norm = canonicalize_for_diff(
            match,
            src_project=dst_project,
            src_location=dst_location,
            dst_project=dst_project,
            dst_location=dst_location,
        )
        if diff_dicts(d_norm, e_norm):
            updates.append((item, match, desired))
    return missing, updates


def plan_ces_child_sync(
    source_app: dict[str, Any],
    target_app_name: str,
    target_client: DialogflowRestClient,
    *,
    src_project: str = "",
    src_location: str = "global",
    id_map: Optional[dict[str, str]] = None,
    mapping: Optional[MappingConfig] = None,
) -> CesChildDiff:
    """Computes missing and drifted CES tools/toolsets against target app."""
    src_tools = source_app.get("tools") or []
    src_toolsets = source_app.get("toolsets") or []
    if not src_tools and not src_toolsets:
        return CesChildDiff()

    loc = get_resource_location(target_app_name) or target_client.location
    ces_client = (target_client if loc == target_client.location else
                  target_client.for_scope(target_client.project_id, loc))
    try:
        existing_tools = ces_client.list_ces_tools(target_app_name)
    except ApiError:
        existing_tools = []
    try:
        existing_toolsets = ces_client.list_ces_toolsets(target_app_name)
    except ApiError:
        existing_toolsets = []

    res_map = id_map or {}
    cfg = mapping or MappingConfig()
    m_tools, u_tools = _match_ces_children(
        src_tools,
        existing_tools,
        src_project=src_project,
        src_location=src_location,
        dst_project=target_client.project_id,
        dst_location=loc,
        id_map=res_map,
        mapping=cfg,
    )
    m_toolsets, u_toolsets = _match_ces_children(
        src_toolsets,
        existing_toolsets,
        src_project=src_project,
        src_location=src_location,
        dst_project=target_client.project_id,
        dst_location=loc,
        id_map=res_map,
        mapping=cfg,
    )
    return CesChildDiff(
        missing_tools=m_tools,
        missing_toolsets=m_toolsets,
        update_tools=u_tools,
        update_toolsets=u_toolsets,
    )


def find_missing_ces_children(
    source_app: dict[str, Any],
    target_app_name: str,
    target_client: DialogflowRestClient,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Finds CES tools/toolsets in ``source_app`` missing in target."""
    diff = plan_ces_child_sync(source_app, target_app_name, target_client)
    return diff.missing_tools, diff.missing_toolsets


def compute_plan_fingerprint(
    plan: MigrationPlan,
    bundle: Optional[ConfigBundle] = None,
) -> str:
    """Computes a deterministic SHA-256 fingerprint over plan and payloads."""
    bundle_digest = ""
    if bundle is not None:
        raw_items = [ordered_items_for_type(bundle, rt) for rt in IMPORT_ORDER]
        bundle_digest = hashlib.sha256(
            json.dumps(raw_items, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")).hexdigest()

    canonical = {
        "bundle_sha256":
            bundle_digest,
        "source_project":
            plan.source_project,
        "source_location":
            plan.source_location,
        "target_project":
            plan.target_project,
        "target_location":
            plan.target_location,
        "conflict_policy":
            plan.conflict_policy.value,
        "preserve_ids":
            plan.preserve_ids,
        "actions": [{
            "resource_type": a.resource_type.value,
            "operation": a.operation.value,
            "source_name": a.source_name,
            "target_name": a.target_name,
            "changed_fields": a.changed_fields,
            "payload": a.payload,
            "extra": a.extra,
        } for a in plan.actions],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_migration_plan(
    bundle: ConfigBundle,
    target_client: DialogflowRestClient,
    conflict_policy: ConflictPolicy = ConflictPolicy.UPDATE,
    preserve_ids: bool = True,
    strip_unsupported_features: bool = False,
    mapping: Optional[MappingConfig] = None,
    inventory: Optional[TargetInventory] = None,
    strict_refs: bool = False,
    allow_unresolved_refs: bool = False,
    preserve_target_fields: Optional[list[str]] = None,
    add_missing_tools: bool = False,
    decisions: Optional[dict[str, ConflictDecision]] = None,
    ignore_conflicts: bool = False,
) -> MigrationPlan:
    """Computes a dry-run migration plan against a target project/location.

    Args:
        bundle: Exported configuration bundle.
        target_client: Target project/location REST client.
        conflict_policy: How to handle existing matching resources.
        preserve_ids: Whether to pass original IDs on creation for supported
            resource types.
        strip_unsupported_features: Whether to strip non-portable profile
            SuggestionFeature types.
        mapping: Optional environment mapping overrides.
        inventory: Optional pre-fetched ``TargetInventory`` (for testing or
            reusing an earlier snapshot).
        strict_refs: Fail preflight on unmapped external/inline tool refs or
            residual source-project references.
        allow_unresolved_refs: Clear unresolved refs instead of failing.
        preserve_target_fields: Field dot-paths preserved from existing target
            resources on update.
        add_missing_tools: If True, add missing tools/toolsets into existing
            target CES apps.

    Returns:
        A ``MigrationPlan`` detailing every planned operation and warning.
    """
    mapping = mapping or MappingConfig()
    src_project = bundle.manifest.source_project
    src_location = bundle.manifest.source_location
    dst_project = target_client.project_id
    dst_location = target_client.location

    needed_types = {
        rtype for rtype in IMPORT_ORDER
        if ordered_items_for_type(bundle, rtype)
    }
    ces_locations = {
        get_resource_location(a.get("name", "")) or dst_location
        for a in bundle.ces_apps
    }
    target_inv = inventory or TargetInventory.fetch(
        target_client,
        needed_types=needed_types,
        ces_locations=ces_locations or None,
    )

    warnings = detect_preflight_warnings(
        bundle,
        target_project=dst_project,
        target_location=dst_location,
        mapping=mapping,
        strict_refs=strict_refs,
        allow_unresolved_refs=allow_unresolved_refs,
    )
    if (ResourceType.COMPANION_AGENT_WORKFLOW in needed_types and
            not target_inv.workflows_available):
        warnings.append(
            BundleWarning(
                severity="warning",
                resource_name=target_client.parent,
                code="TARGET_WORKFLOWS_UNAVAILABLE",
                message=
                (f"Target '{target_client.parent}' returned HTTP 404 / "
                 "UNIMPLEMENTED for companionAgentWorkflows (not allowlisted). "
                 "Workflows will be skipped during import."),
            ))

    plan = MigrationPlan(
        source_project=src_project,
        source_location=src_location,
        target_project=dst_project,
        target_location=dst_location,
        conflict_policy=conflict_policy,
        preserve_ids=preserve_ids,
        warnings=warnings,
    )

    projected_id_map: dict[str, str] = {}
    bundled_ces_apps = {
        app.get("name", "") for app in bundle.ces_apps if app.get("name")
    }
    existing_ids_by_col: dict[str, set[str]] = {
        _COLLECTION_NAMES[rt]: {
            get_resource_id(c)
            for c in target_inv.by_type.get(rt, [])
            if get_resource_id(c)
        } for rt in IMPORT_ORDER
    }

    for rtype in IMPORT_ORDER:
        items = ordered_items_for_type(bundle, rtype)
        if not items:
            continue

        collection = _COLLECTION_NAMES[rtype]
        for item in items:
            src_name = item.get("name", "")
            display = get_display_name(item)

            if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                    not target_inv.workflows_available):
                plan.actions.append(
                    PlannedAction(
                        resource_type=rtype,
                        operation=ActionOp.WARN,
                        source_name=src_name,
                        display_name=display,
                        reason=("Target project not allowlisted for "
                                "companionAgentWorkflows"),
                    ))
                continue

            eff_policy, dec = resolve_effective_policy(src_name,
                                                       conflict_policy,
                                                       decisions)
            existing = None
            cand_names: list[str] = []
            if eff_policy != ConflictPolicy.CREATE_NEW:
                all_matches = target_inv.find_matches(
                    rtype,
                    item,
                    target_project=dst_project,
                    target_location=dst_location,
                    mapping=mapping,
                    preserve_ids=preserve_ids,
                    decision=dec,
                )
                if len(all_matches) == 1:
                    existing = all_matches[0]
                elif len(all_matches) > 1:
                    cand_names = [
                        m.get("name", "") for m in all_matches if m.get("name")
                    ]
                    if ignore_conflicts:
                        existing = all_matches[0]
                    else:
                        plan.warnings.append(
                            BundleWarning(
                                severity="error",
                                resource_name=src_name or display,
                                code="AMBIGUOUS_TARGET_MATCH",
                                message=(
                                    f"Multiple target matches found for "
                                    f"{display!r}: " + ", ".join(cand_names) +
                                    ". Resolve via --decisions-file, "
                                    "mapping.json, or --ignore-conflicts."),
                            ))

            desired_payload = rewrite_resource_payload(
                item,
                src_project=src_project,
                src_location=src_location,
                dst_project=dst_project,
                dst_location=dst_location,
                id_map=projected_id_map,
                mapping=mapping,
                strip_readonly=True,
            )
            if allow_unresolved_refs:
                clear_unresolved_references(
                    desired_payload,
                    src_project=src_project,
                    dst_project=dst_project,
                    mapping=mapping,
                )
            if (strip_unsupported_features and
                    rtype == ResourceType.CONVERSATION_PROFILE):
                strip_unsupported_profile_features(desired_payload)

            if not allow_unresolved_refs:
                for code, _, msg in detect_residual_references(
                        desired_payload,
                        src_project=src_project,
                        dst_project=dst_project,
                        bundled_ces_apps=bundled_ces_apps,
                        mapping=mapping,
                ):
                    sev = "error" if strict_refs else "warning"
                    if not any(w.resource_name ==
                               (src_name or display) and w.code == code
                               for w in plan.warnings):
                        plan.warnings.append(
                            BundleWarning(
                                severity=sev,
                                resource_name=src_name or display,
                                code=code,
                                message=msg,
                            ))

            if existing is not None:
                existing_name = existing.get("name", "")
                if src_name and existing_name:
                    projected_id_map[src_name] = existing_name

                if eff_policy == ConflictPolicy.SKIP:
                    plan.actions.append(
                        PlannedAction(
                            resource_type=rtype,
                            operation=ActionOp.SKIP,
                            source_name=src_name,
                            target_name=existing_name,
                            display_name=display,
                            reason=("Exists in target (--on-conflict=skip / "
                                    "reuse)"),
                            candidates=cand_names,
                        ))
                    continue

                if rtype == ResourceType.CES_APP:
                    ces_diff = plan_ces_child_sync(
                        item,
                        existing_name,
                        target_client,
                        src_project=src_project,
                        src_location=src_location,
                        id_map=projected_id_map,
                        mapping=mapping,
                    )
                    m_tools = (ces_diff.missing_tools
                               if add_missing_tools else [])
                    m_ts = (ces_diff.missing_toolsets
                            if add_missing_tools else [])
                    u_tools = (ces_diff.update_tools
                               if eff_policy == ConflictPolicy.UPDATE else [])
                    u_ts = (ces_diff.update_toolsets
                            if eff_policy == ConflictPolicy.UPDATE else [])
                    if m_tools or m_ts or u_tools or u_ts:
                        parts: list[str] = []
                        if m_tools or m_ts:
                            parts.append(f"Add {len(m_tools)} CES tool(s), "
                                         f"{len(m_ts)} toolset(s)")
                        if u_tools or u_ts:
                            parts.append(f"PATCH {len(u_tools)} CES tool(s), "
                                         f"{len(u_ts)} toolset(s)")
                        plan.actions.append(
                            PlannedAction(
                                resource_type=rtype,
                                operation=ActionOp.UPDATE,
                                source_name=src_name,
                                target_name=existing_name,
                                display_name=display,
                                reason="; ".join(parts),
                                extra={
                                    "missing_ces_tools": len(m_tools),
                                    "missing_ces_toolsets": len(m_ts),
                                    "updated_ces_tools": len(u_tools),
                                    "updated_ces_toolsets": len(u_ts),
                                },
                            ))
                        continue
                    plan.actions.append(
                        PlannedAction(
                            resource_type=rtype,
                            operation=ActionOp.SKIP,
                            source_name=src_name,
                            target_name=existing_name,
                            display_name=display,
                            reason="CES app already exists in target",
                        ))
                    continue

                existing_for_diff = existing
                if (rtype == ResourceType.COMPANION_AGENT_WORKFLOW and
                        existing_name):
                    if "steps" not in existing:
                        existing_for_diff = target_client.get_workflow(
                            existing_name)
                    # Check whether the target workflow has unpublished DRAFT
                    # edits that differ from its LIVE version.
                    try:
                        live_wf = target_client.get_workflow(
                            existing_name, version_type="LIVE")
                        draft_wf = target_client.get_workflow(
                            existing_name, version_type="DRAFT")
                        if live_wf and draft_wf:
                            live_norm = canonicalize_for_diff(
                                live_wf,
                                src_project=dst_project,
                                src_location=dst_location,
                                dst_project=dst_project,
                                dst_location=dst_location,
                                project_number=target_inv.project_number,
                            )
                            draft_norm = canonicalize_for_diff(
                                draft_wf,
                                src_project=dst_project,
                                src_location=dst_location,
                                dst_project=dst_project,
                                dst_location=dst_location,
                                project_number=target_inv.project_number,
                            )
                            if diff_canonical_resources(draft_norm, live_norm):
                                plan.warnings.append(
                                    BundleWarning(
                                        severity="warning",
                                        resource_name=existing_name,
                                        code="UNPUBLISHED_WORKFLOW_DRAFT",
                                        message=(
                                            f"Target workflow '{display}' has "
                                            "unpublished DRAFT edits differing "
                                            "from LIVE; updating will "
                                            "overwrite the draft."
                                        ),
                                    ))
                    except ApiError:
                        pass

                if preserve_target_fields:
                    apply_preserve_target_fields(desired_payload,
                                                 existing_for_diff,
                                                 preserve_target_fields)

                desired_norm = canonicalize_for_diff(
                    desired_payload,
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
                changed = diff_canonical_resources(desired_norm, existing_norm)
                if not changed:
                    plan.actions.append(
                        PlannedAction(
                            resource_type=rtype,
                            operation=ActionOp.SKIP,
                            source_name=src_name,
                            target_name=existing_name,
                            display_name=display,
                            reason="No configuration drift",
                        ))
                else:
                    plan.actions.append(
                        PlannedAction(
                            resource_type=rtype,
                            operation=ActionOp.UPDATE,
                            source_name=src_name,
                            target_name=existing_name,
                            display_name=display,
                            changed_fields=changed,
                            payload=desired_payload,
                            reason=f"{len(changed)} field(s) differ",
                        ))
            else:
                src_id = get_resource_id(item)
                item_dst_loc = (get_resource_location(src_name) or dst_location
                                if rtype == ResourceType.CES_APP else
                                dst_location)
                supports_custom_id = (preserve_ids and
                                      (rtype in ID_PRESERVING_TYPES or
                                       rtype == ResourceType.CES_APP) and
                                      bool(src_id))
                if supports_custom_id:
                    chosen_id = (resolve_non_colliding_id(
                        src_id, existing_ids_by_col[collection]) if eff_policy
                                 == ConflictPolicy.CREATE_NEW else src_id)
                    existing_ids_by_col[collection].add(chosen_id)
                    predicted_target = (
                        f"projects/{dst_project}/locations/{item_dst_loc}/"
                        f"{collection}/{chosen_id}")
                else:
                    predicted_target = (
                        f"projects/{dst_project}/locations/{item_dst_loc}/"
                        f"{collection}/<new:{src_id or display}>")
                if src_name:
                    projected_id_map[src_name] = predicted_target

                extra: dict[str, Any] = {}
                if rtype == ResourceType.KNOWLEDGE_BASE:
                    kb_match = next(
                        (e for e in bundle.knowledge_bases
                         if e.knowledge_base.get("name") == src_name),
                        None,
                    )
                    if kb_match:
                        extra["document_count"] = len(kb_match.documents)

                plan.actions.append(
                    PlannedAction(
                        resource_type=rtype,
                        operation=ActionOp.CREATE,
                        source_name=src_name,
                        target_name=predicted_target,
                        display_name=display,
                        payload=desired_payload,
                        reason="Not present in target",
                        extra=extra,
                        candidates=cand_names,
                    ))

    plan.fingerprint = compute_plan_fingerprint(plan, bundle=bundle)
    return plan
