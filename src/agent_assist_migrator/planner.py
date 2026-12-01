"""Planning and semantic diffing against a live target environment."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.models import (
    ActionOp,
    BundleWarning,
    ConfigBundle,
    ConflictPolicy,
    ID_PRESERVING_TYPES,
    IMPORT_ORDER,
    MappingConfig,
    MigrationPlan,
    PlannedAction,
    ResourceType,
)
from agent_assist_migrator.rewriter import (
    canonicalize_for_diff,
    detect_preflight_warnings,
    diff_dicts,
    get_display_name,
    get_resource_id,
    get_resource_location,
    rewrite_resource_payload,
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

    def find_match(
        self,
        resource_type: ResourceType,
        source_resource: dict[str, Any],
        target_project: str,
        target_location: str,
        mapping: Optional[MappingConfig] = None,
        preserve_ids: bool = True,
    ) -> Optional[dict[str, Any]]:
        """Finds an existing matching resource in the target inventory."""
        candidates = self.by_type.get(resource_type, [])
        src_name = source_resource.get("name", "")

        # 1. Explicit resource_map target name
        if mapping and src_name in mapping.resource_map:
            mapped_name = mapping.resource_map[src_name]
            for cand in candidates:
                if cand.get("name") == mapped_name:
                    return cand

        # 2. CES app map
        if resource_type == ResourceType.CES_APP and mapping:
            if src_name in mapping.ces_app_map:
                mapped_app = mapping.ces_app_map[src_name]
                for cand in candidates:
                    if cand.get("name") == mapped_app:
                        return cand

        # 3. ID-preserving resources matched by exact ID
        src_id = get_resource_id(source_resource)
        if preserve_ids and resource_type in ID_PRESERVING_TYPES and src_id:
            collection = _COLLECTION_NAMES[resource_type]
            expected = (
                f"projects/{target_project}/locations/{target_location}/"
                f"{collection}/{src_id}")
            for cand in candidates:
                if cand.get("name") == expected:
                    return cand

        # 4. Match by displayName / display_name
        display = (source_resource.get("displayName") or
                   source_resource.get("display_name") or "").strip()
        if display:
            matches = [
                cand for cand in candidates
                if (cand.get("displayName") or cand.get("display_name") or ""
                   ).strip() == display
            ]
            if len(matches) == 1:
                return matches[0]

        # 5. Generators have no displayName; match by unique description or ID
        if resource_type == ResourceType.GENERATOR:
            if src_id:
                for cand in candidates:
                    if get_resource_id(cand) == src_id:
                        return cand
            desc = (source_resource.get("description") or "").strip()
            if desc:
                matches = [
                    cand for cand in candidates
                    if (cand.get("description") or "").strip() == desc
                ]
                if len(matches) == 1:
                    return matches[0]

        return None


def _bundle_items_for_type(bundle: ConfigBundle,
                           resource_type: ResourceType) -> list[dict[str, Any]]:
    """Returns the raw resource dicts from a bundle for ``resource_type``."""
    mapping: dict[ResourceType, list[dict[str, Any]]] = {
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
    return mapping[resource_type]


def build_migration_plan(
    bundle: ConfigBundle,
    target_client: DialogflowRestClient,
    conflict_policy: ConflictPolicy = ConflictPolicy.UPDATE,
    preserve_ids: bool = True,
    strip_unsupported_features: bool = False,
    mapping: Optional[MappingConfig] = None,
    inventory: Optional[TargetInventory] = None,
) -> MigrationPlan:
    """Computes a dry-run migration plan against a target project/location.

    Args:
        bundle: Exported configuration bundle.
        target_client: Target project/location REST client.
        conflict_policy: How to handle existing matching resources.
        preserve_ids: Whether to pass original IDs on creation for supported
            resource types.
        mapping: Optional environment mapping overrides.
        inventory: Optional pre-fetched ``TargetInventory`` (for testing or
            reusing an earlier snapshot).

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
        if _bundle_items_for_type(bundle, rtype)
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

    for rtype in IMPORT_ORDER:
        items = _bundle_items_for_type(bundle, rtype)
        if not items:
            continue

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
            if (strip_unsupported_features and
                    rtype == ResourceType.CONVERSATION_PROFILE):
                strip_unsupported_profile_features(desired_payload)

            if existing is not None:
                existing_name = existing.get("name", "")
                if src_name and existing_name:
                    projected_id_map[src_name] = existing_name

                if conflict_policy == ConflictPolicy.SKIP:
                    plan.actions.append(
                        PlannedAction(
                            resource_type=rtype,
                            operation=ActionOp.SKIP,
                            source_name=src_name,
                            target_name=existing_name,
                            display_name=display,
                            reason="Exists in target (--on-conflict=skip)",
                        ))
                    continue

                if rtype == ResourceType.CES_APP:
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
                        existing_name and "steps" not in existing):
                    existing_for_diff = target_client.get_workflow(
                        existing_name)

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
                changed = diff_dicts(desired_norm, existing_norm)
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
                collection = _COLLECTION_NAMES[rtype]
                item_dst_loc = (get_resource_location(src_name) or dst_location
                                if rtype == ResourceType.CES_APP else
                                dst_location)
                if preserve_ids and rtype in ID_PRESERVING_TYPES and src_id:
                    predicted_target = (
                        f"projects/{dst_project}/locations/{item_dst_loc}/"
                        f"{collection}/{src_id}")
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
                    ))

    return plan
