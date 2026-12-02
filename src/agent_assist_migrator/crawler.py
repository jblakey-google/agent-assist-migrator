"""Export crawler for Dialogflow Conversation Profiles and Companion Agents."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Callable, Optional

from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.models import (
    BundleManifest,
    BundleWarning,
    ConfigBundle,
    KnowledgeBaseEntry,
    ResourceType,
)
from agent_assist_migrator.rewriter import (
    detect_preflight_warnings,
    extract_ces_app_names,
    extract_external_references,
    extract_nested_workflow_refs,
    get_resource_location,
    sort_workflows_topologically,
)

_WORKFLOW_NAME_RE = re.compile(r"projects/[^/\s\"')]+/locations/[^/\s\"')]+"
                               r"/companionAgentWorkflows/[A-Za-z0-9_-]+")


def _extract_workflow_refs(companion_agents: list[dict[str, Any]]) -> set[str]:
    """Extracts workflow resource names referenced by CompanionAgents."""
    refs: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            refs.update(_WORKFLOW_NAME_RE.findall(node))
        elif isinstance(node, dict):
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for ca in companion_agents:
        for spec in ca.get("companionAgentWorkflowSpecs", []) or []:
            if isinstance(spec, dict) and isinstance(spec.get("workflow"), str):
                refs.add(spec["workflow"])
        _walk(ca)
    return refs


def _extract_profile_dependencies(
    profile: dict[str, Any],) -> tuple[set[str], set[str], set[str]]:
    """Extracts companion agent, generator, and KB names from a profile."""
    companion_agents: set[str] = set()
    generators: set[str] = set()
    knowledge_bases: set[str] = set()

    haa = profile.get("humanAgentAssistantConfig", {})
    for cfg_key in ("humanAgentSuggestionConfig", "endUserSuggestionConfig"):
        cfg = haa.get(cfg_key)
        if not isinstance(cfg, dict):
            continue
        ca = cfg.get("companionAgent")
        if isinstance(ca, str) and ca:
            companion_agents.add(ca)
        for gen in cfg.get("generators", []) or []:
            if isinstance(gen, str) and gen:
                generators.add(gen)
        for fc in cfg.get("featureConfigs", []) or []:
            if not isinstance(fc, dict):
                continue
            qc = fc.get("queryConfig", {})
            if not isinstance(qc, dict):
                continue
            kb_src = qc.get("knowledgeBaseQuerySource", {})
            if isinstance(kb_src, dict):
                for kb in kb_src.get("knowledgeBases", []) or []:
                    if isinstance(kb, str) and kb:
                        knowledge_bases.add(kb)
            doc_src = qc.get("documentQuerySource", {})
            if isinstance(doc_src, dict):
                for doc in doc_src.get("documents", []) or []:
                    if isinstance(doc, str) and "/knowledgeBases/" in doc:
                        # projects/.../knowledgeBases/{kb}/documents/{doc}
                        kb_part = doc.split("/documents/")[0]
                        knowledge_bases.add(kb_part)

    return companion_agents, generators, knowledge_bases


def _resolve_selectors(
    items: list[dict[str, Any]],
    selectors: list[str],
    kind_label: str,
) -> list[dict[str, Any]]:
    """Matches selectors by full name, ID, displayName, or description."""
    selected: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for sel in selectors:
        matches = [
            item for item in items if item.get("name") == sel or
            item.get("name", "").split("/")[-1] == sel or
            item.get("displayName") == sel or item.get("display_name") == sel or
            (not item.get("displayName") and not item.get("display_name") and
             item.get("description") == sel)
        ]
        if not matches:
            raise ValueError(
                f"{kind_label} selector {sel!r} did not match any resource in "
                "source project/location.")
        for match in matches:
            name = match.get("name", "")
            if name not in seen_names:
                seen_names.add(name)
                selected.append(match)
    return selected


def export_bundle(
    client: DialogflowRestClient,
    profiles: Optional[list[str]] = None,
    export_all: bool = False,
    include_workflows: Optional[bool] = None,
    include_ces_apps: bool = False,
    only_types: Optional[set[ResourceType]] = None,
    workflows: Optional[list[str]] = None,
    companion_agents: Optional[list[str]] = None,
    generators: Optional[list[str]] = None,
    tools: Optional[list[str]] = None,
    workflow_version: Optional[str] = None,
    client_factory: Optional[Callable[[str, str], DialogflowRestClient]] = None,
) -> ConfigBundle:
    """Exports Dialogflow Agent Assist resources into a ``ConfigBundle``.

    Args:
        client: Authenticated REST client for the source project/location.
        profiles: Optional list of ConversationProfile IDs, names, or
            displayNames to export along with their transitive dependencies.
        export_all: If True, exports all supported resources in the source
            project/location.
        include_workflows: ``True`` to require workflows, ``False`` to skip,
            or ``None`` (default) for best-effort export that gracefully skips
            if the project is not allowlisted for ``companionAgentWorkflows``.
        include_ces_apps: Whether to also export referenced CES apps via
            ``ces.googleapis.com/v1beta``.
        only_types: Optional subset of resource types to include.
        workflows: Optional standalone Workflow IDs/names/displayNames.
        companion_agents: Optional standalone CompanionAgent IDs/names.
        generators: Optional standalone Generator IDs/names.
        tools: Optional standalone Tool IDs/names.
        workflow_version: Optional ``DRAFT`` or ``LIVE`` version view for
            workflow retrieval.
        client_factory: Optional ``(project, location) -> DialogflowRestClient``
            builder when referenced resources reside in another location.

    Returns:
        Populated ``ConfigBundle``.

    Raises:
        ValueError: If no root selectors or ``--all``/``--only`` are given, or
            if a selector matches nothing.
        ApiError: If an essential API call fails.
    """
    has_standalone = any(
        (profiles, workflows, companion_agents, generators, tools))
    if not has_standalone and not export_all and not only_types:
        raise ValueError(
            "Specify --profile, --workflow, --companion-agent, --generator, "
            "--tool, --all, or --only.")

    wf_version = workflow_version.upper() if workflow_version else None

    def _want(rtype: ResourceType) -> bool:
        return only_types is None or rtype in only_types

    warnings: list[BundleWarning] = []
    scoped_clients: dict[tuple[str, str], DialogflowRestClient] = {
        (client.project_id, client.location): client
    }

    def _client_for(res_name: str) -> DialogflowRestClient:
        loc = get_resource_location(res_name) or client.location
        parts = res_name.split("/")
        proj = parts[1] if len(
            parts) >= 2 and parts[0] == "projects" else client.project_id
        key = (proj, loc)
        if key not in scoped_clients:
            if client_factory is not None:
                scoped_clients[key] = client_factory(proj, loc)
            else:
                scoped_clients[key] = client.for_scope(proj, loc)
        return scoped_clients[key]

    exported_profiles: list[dict[str, Any]] = []
    exported_ca_map: dict[str, dict[str, Any]] = {}
    exported_gen_map: dict[str, dict[str, Any]] = {}
    exported_tool_map: dict[str, dict[str, Any]] = {}
    exported_kb_map: dict[str, KnowledgeBaseEntry] = {}
    exported_wf_map: dict[str, dict[str, Any]] = {}
    exported_ces_apps: list[dict[str, Any]] = []

    if export_all or (only_types is not None and not has_standalone):
        if _want(ResourceType.CONVERSATION_PROFILE):
            exported_profiles = client.list_conversation_profiles()
        if _want(ResourceType.COMPANION_AGENT):
            for ca in client.list_companion_agents():
                exported_ca_map[ca["name"]] = ca
        if _want(ResourceType.GENERATOR):
            for gen in client.list_generators():
                exported_gen_map[gen["name"]] = gen
        if _want(ResourceType.TOOL):
            for tool in client.list_tools():
                exported_tool_map[tool["name"]] = tool
        if _want(ResourceType.KNOWLEDGE_BASE):
            for kb in client.list_knowledge_bases():
                docs = client.list_documents(kb["name"])
                exported_kb_map[kb["name"]] = KnowledgeBaseEntry(
                    knowledge_base=kb, documents=docs)
    else:
        ca_refs: set[str] = set()
        gen_refs: set[str] = set()
        kb_refs: set[str] = set()
        tool_refs: set[str] = set()

        if profiles:
            all_profiles = client.list_conversation_profiles()
            selected_profiles = _resolve_selectors(all_profiles, profiles,
                                                   "ConversationProfile")
            if _want(ResourceType.CONVERSATION_PROFILE):
                exported_profiles = selected_profiles
            for prof in selected_profiles:
                p_ca, p_gen, p_kb = _extract_profile_dependencies(prof)
                ca_refs |= p_ca
                gen_refs |= p_gen
                kb_refs |= p_kb

        if companion_agents:
            all_cas = client.list_companion_agents()
            selected_cas = _resolve_selectors(all_cas, companion_agents,
                                              "CompanionAgent")
            if _want(ResourceType.COMPANION_AGENT):
                for ca in selected_cas:
                    exported_ca_map[ca["name"]] = ca

        if _want(ResourceType.COMPANION_AGENT):
            for ca_name in sorted(ca_refs):
                if ca_name in exported_ca_map:
                    continue
                try:
                    exported_ca_map[ca_name] = _client_for(
                        ca_name).get_companion_agent(ca_name)
                except ApiError as err:
                    warnings.append(
                        BundleWarning(
                            severity="warning",
                            resource_name=ca_name,
                            code="MISSING_DEPENDENCY",
                            message=f"Failed to fetch CompanionAgent: {err}",
                        ))

        if generators:
            all_gens = client.list_generators()
            selected_gens = _resolve_selectors(all_gens, generators,
                                               "Generator")
            if _want(ResourceType.GENERATOR):
                for gen in selected_gens:
                    exported_gen_map[gen["name"]] = gen
                    for t in gen.get("tools", []) or []:
                        if isinstance(t, str) and t:
                            tool_refs.add(t)

        if _want(ResourceType.GENERATOR):
            for gen_name in sorted(gen_refs):
                if gen_name in exported_gen_map:
                    continue
                try:
                    gen_obj = _client_for(gen_name).get_generator(gen_name)
                    exported_gen_map[gen_name] = gen_obj
                    for t in gen_obj.get("tools", []) or []:
                        if isinstance(t, str) and t:
                            tool_refs.add(t)
                except ApiError as err:
                    warnings.append(
                        BundleWarning(
                            severity="warning",
                            resource_name=gen_name,
                            code="MISSING_DEPENDENCY",
                            message=f"Failed to fetch Generator: {err}",
                        ))

        if tools:
            all_tools = client.list_tools()
            selected_tools = _resolve_selectors(all_tools, tools, "Tool")
            if _want(ResourceType.TOOL):
                for tool in selected_tools:
                    exported_tool_map[tool["name"]] = tool

        if _want(ResourceType.TOOL):
            for tool_name in sorted(tool_refs):
                if tool_name in exported_tool_map:
                    continue
                try:
                    exported_tool_map[tool_name] = _client_for(
                        tool_name).get_tool(tool_name)
                except ApiError as err:
                    warnings.append(
                        BundleWarning(
                            severity="warning",
                            resource_name=tool_name,
                            code="MISSING_DEPENDENCY",
                            message=f"Failed to fetch Tool: {err}",
                        ))

        if _want(ResourceType.KNOWLEDGE_BASE):
            for kb_name in sorted(kb_refs):
                try:
                    kb_client = _client_for(kb_name)
                    kb_obj = kb_client.get_knowledge_base(kb_name)
                    docs = kb_client.list_documents(kb_name)
                    exported_kb_map[kb_name] = KnowledgeBaseEntry(
                        knowledge_base=kb_obj, documents=docs)
                except ApiError as err:
                    warnings.append(
                        BundleWarning(
                            severity="warning",
                            resource_name=kb_name,
                            code="MISSING_DEPENDENCY",
                            message=f"Failed to fetch KnowledgeBase: {err}",
                        ))

    workflows_status = "skipped"
    if _want(ResourceType.COMPANION_AGENT_WORKFLOW
            ) and include_workflows is not False:
        try:
            wf_queue: list[str] = []
            if export_all or (only_types is not None and not has_standalone):
                wf_summaries = client.list_workflows(version_type=wf_version)
                wf_queue.extend(
                    wf["name"] for wf in wf_summaries if wf.get("name"))
            else:
                if workflows:
                    all_wfs = client.list_workflows(version_type=wf_version)
                    selected_wfs = _resolve_selectors(all_wfs, workflows,
                                                      "CompanionAgentWorkflow")
                    wf_queue.extend(
                        wf["name"] for wf in selected_wfs if wf.get("name"))
                wf_queue.extend(
                    sorted(
                        _extract_workflow_refs(list(exported_ca_map.values()))))

            seen_wf_names: set[str] = set()
            while wf_queue:
                wf_name = wf_queue.pop(0)
                if not wf_name or wf_name in seen_wf_names:
                    continue
                seen_wf_names.add(wf_name)
                try:
                    wf_obj = _client_for(wf_name).get_workflow(
                        wf_name, version_type=wf_version)
                    exported_wf_map[wf_obj.get("name") or wf_name] = wf_obj
                    for nested_name in sorted(
                            extract_nested_workflow_refs(wf_obj)):
                        if nested_name not in seen_wf_names:
                            wf_queue.append(nested_name)
                except ApiError as err:
                    if err.is_unimplemented() and include_workflows is None:
                        raise
                    warnings.append(
                        BundleWarning(
                            severity="warning",
                            resource_name=wf_name,
                            code="MISSING_DEPENDENCY",
                            message=f"Failed to fetch Workflow: {err}",
                        ))
            workflows_status = "exported"
        except ApiError as err:
            if err.is_unimplemented() and include_workflows is None:
                workflows_status = "unavailable"
            else:
                raise

    exported_workflows = sort_workflows_topologically(
        sorted(exported_wf_map.values(), key=lambda r: r.get("name", "")))

    if include_ces_apps and _want(ResourceType.CES_APP):
        ces_app_names: set[str] = set()
        for item in [
                *exported_profiles,
                *exported_ca_map.values(),
                *exported_gen_map.values(),
                *exported_workflows,
        ]:
            ces_app_names.update(extract_ces_app_names(item))
        for app_name in sorted(ces_app_names):
            try:
                ces_client = _client_for(app_name)
                app_meta = ces_client.get_ces_app(app_name)
                app_archive = ces_client.export_ces_app(app_name)
                ces_tools: list[dict[str, Any]] = []
                ces_toolsets: list[dict[str, Any]] = []
                try:
                    ces_tools = ces_client.list_ces_tools(app_name)
                except ApiError:
                    ces_tools = []
                try:
                    ces_toolsets = ces_client.list_ces_toolsets(app_name)
                except ApiError:
                    ces_toolsets = []
                exported_ces_apps.append({
                    "name": app_name,
                    "displayName": app_meta.get("displayName", ""),
                    "appContent": app_archive.get("appContent", ""),
                    "appUri": app_archive.get("appUri", ""),
                    "tools": ces_tools,
                    "toolsets": ces_toolsets,
                })
            except (ApiError, TimeoutError) as err:
                warnings.append(
                    BundleWarning(
                        severity="warning",
                        resource_name=app_name,
                        code="CES_EXPORT_FAILED",
                        message=f"Could not export CES app '{app_name}': {err}",
                    ))

    bundle = ConfigBundle(
        manifest=BundleManifest(
            schema_version="1.0",
            source_project=client.project_id,
            source_location=client.location,
            exported_at=datetime.now(timezone.utc).isoformat(),
            root_profiles=[
                p.get("name", "") for p in exported_profiles if p.get("name")
            ],
            workflows_status=workflows_status,
        ),
        knowledge_bases=sorted(
            exported_kb_map.values(),
            key=lambda e: e.knowledge_base.get("name", ""),
        ),
        tools=sorted(exported_tool_map.values(),
                     key=lambda r: r.get("name", "")),
        ces_apps=sorted(exported_ces_apps, key=lambda r: r.get("name", "")),
        workflows=exported_workflows,
        generators=sorted(exported_gen_map.values(),
                          key=lambda r: r.get("name", "")),
        companion_agents=sorted(exported_ca_map.values(),
                                key=lambda r: r.get("name", "")),
        profiles=sorted(exported_profiles, key=lambda r: r.get("name", "")),
    )

    bundle.manifest.counts = {
        "profiles": len(bundle.profiles),
        "companion_agents": len(bundle.companion_agents),
        "workflows": len(bundle.workflows),
        "generators": len(bundle.generators),
        "tools": len(bundle.tools),
        "knowledge_bases": len(bundle.knowledge_bases),
        "documents": sum(len(kb.documents) for kb in bundle.knowledge_bases),
        "ces_apps": len(bundle.ces_apps),
    }
    bundle.manifest.external_references = extract_external_references(bundle)
    bundle.manifest.warnings = [
        *warnings,
        *detect_preflight_warnings(
            bundle,
            target_project=client.project_id,
            target_location=client.location,
        ),
    ]
    return bundle
