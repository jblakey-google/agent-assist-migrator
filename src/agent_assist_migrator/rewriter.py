"""Reference discovery, rewriting, secret expansion, and preflight checks."""

from __future__ import annotations

import base64
import copy
import io
import json
import os
import re
import shlex
from typing import Any, Optional
import zipfile

from agent_assist_migrator.models import (
    BundleWarning,
    ConfigBundle,
    ExternalReference,
    MappingConfig,
)

# Fields returned by Dialogflow/CES GET endpoints that must not be sent on
# CREATE or PATCH (output-only or server-managed).
# Note: "name" is top-level-only (nested objects like workflow variables and
# OpenAPI schemas use "name" as a required input field).
TOP_LEVEL_READ_ONLY_FIELDS: frozenset[str] = frozenset({"name"})

READ_ONLY_FIELDS: frozenset[str] = frozenset({
    "createTime",
    "updateTime",
    "create_time",
    "update_time",
    "satisfiesPzs",
    "satisfiesPzi",
    "duplicateCheckResult",
    "state",
    "latestReloadStatus",
    "extractiveSearchInfo",
    "etag",
    "projectNumber",
})

# SuggestionFeature.type values returned by GET that v2beta1 POST/PATCH rejects
# on non-allowlisted or standard projects.
NON_PORTABLE_SUGGESTION_FEATURES: frozenset[str] = frozenset({
    "SPELL_GRAMMAR_CORRECTION",
})

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_RESOURCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ces_tool",
        re.compile(r"^projects/(?P<project>[^/]+)/locations/(?P<location>[^/]+)"
                   r"/apps/(?P<app>[^/]+)/tools/[^/]+$"),
    ),
    (
        "ces_toolset",
        re.compile(r"^projects/(?P<project>[^/]+)/locations/(?P<location>[^/]+)"
                   r"/apps/(?P<app>[^/]+)/toolsets/[^/]+$"),
    ),
    (
        "ces_app",
        re.compile(r"^projects/(?P<project>[^/]+)/locations/(?P<location>[^/]+)"
                   r"/apps/[^/]+$"),
    ),
    (
        "datastore",
        re.compile(r"^projects/(?P<project>[^/]+)/locations/(?P<location>[^/]+)"
                   r"/collections/[^/]+/dataStores/[^/]+$"),
    ),
    (
        "cx_agent",
        re.compile(r"^projects/(?P<project>[^/]+)/locations/(?P<location>[^/]+)"
                   r"/agents/[^/]+$"),
    ),
    (
        "service_directory",
        re.compile(r"^projects/(?P<project>[^/]+)/locations/(?P<location>[^/]+)"
                   r"/namespaces/[^/]+/services/[^/]+$"),
    ),
    (
        "secret_version",
        re.compile(r"^projects/(?P<project>[^/]+)/secrets/(?P<secret>[^/]+)"
                   r"/versions/[^/]+$"),
    ),
    (
        "secret",
        re.compile(r"^projects/(?P<project>[^/]+)/secrets/[^/]+$"),
    ),
    (
        "inspect_template",
        re.compile(
            r"^projects/(?P<project>[^/]+)(?:/locations/(?P<location>[^/]+))?"
            r"/inspectTemplates/[^/]+$"),
    ),
    (
        "deidentify_template",
        re.compile(
            r"^projects/(?P<project>[^/]+)(?:/locations/(?P<location>[^/]+))?"
            r"/deidentifyTemplates/[^/]+$"),
    ),
    (
        "security_settings",
        re.compile(
            r"^projects/(?P<project>[^/]+)(?:/locations/(?P<location>[^/]+))?"
            r"/securitySettings/[^/]+$"),
    ),
    (
        "pubsub_topic",
        re.compile(r"^projects/(?P<project>[^/]+)/topics/[^/]+$"),
    ),
    (
        "gcs_uri",
        re.compile(r"^gs://[^/]+(?:/.*)?$"),
    ),
)

_INTERNAL_DF_RE = re.compile(
    r"^projects/[^/]+/locations/[^/]+/"
    r"(?:conversationProfiles|companionAgents|companionAgentWorkflows|"
    r"generators|tools|knowledgeBases)/")

_WORKFLOW_NAME_RE = re.compile(
    r"projects/[^/]+/locations/[^/]+/companionAgentWorkflows/[A-Za-z0-9_-]+")

_INLINE_TOOL_TAG_RE = re.compile(r"\{@TOOL:\s*([^}]+?)\s*\}")
_EMBEDDED_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_version",
        re.compile(r"projects/[^/\s\"'`}]+/secrets/[^/\s\"'`}]+/"
                   r"versions/[^/\s\"'`}]+"),
    ),
    (
        "secret",
        re.compile(r"projects/[^/\s\"'`}]+/secrets/[^/\s\"'`}]+"),
    ),
    (
        "service_directory",
        re.compile(r"projects/[^/\s\"'`}]+/locations/[^/\s\"'`}]+/"
                   r"namespaces/[^/\s\"'`}]+/services/[^/\s\"'`}]+"),
    ),
    (
        "inspect_template",
        re.compile(r"projects/[^/\s\"'`}]+(?:/locations/[^/\s\"'`}]+)?/"
                   r"inspectTemplates/[^/\s\"'`}]+"),
    ),
    (
        "deidentify_template",
        re.compile(r"projects/[^/\s\"'`}]+(?:/locations/[^/\s\"'`}]+)?/"
                   r"deidentifyTemplates/[^/\s\"'`}]+"),
    ),
)


def expand_env_vars(value: str) -> str:
    """Expands ``${VAR_NAME}`` placeholders using ``os.environ``.

    Args:
        value: Input string that may contain ``${VAR}`` placeholders.

    Returns:
        Expanded string; unset placeholders are left untouched.
    """
    return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), m.group(0)),
                           value)


def get_display_name(resource: dict[str, Any]) -> str:
    """Returns the best human-readable label for a resource dict."""
    for key in ("displayName", "display_name", "toolKey", "description"):
        val = resource.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    name = resource.get("name", "")
    if isinstance(name, str) and name:
        return name.split("/")[-1]
    return "<unnamed>"


def get_resource_id(resource: dict[str, Any]) -> str:
    """Extracts the trailing ID segment from ``resource['name']``."""
    name = resource.get("name", "")
    if isinstance(name, str) and name:
        return name.split("/")[-1]
    return ""


def get_resource_location(resource_name: str) -> Optional[str]:
    """Extracts ``{location}`` from ``projects/{p}/locations/{l}/...``."""
    match = re.match(r"^projects/[^/]+/locations/([^/]+)(?:/|$)", resource_name)
    return match.group(1) if match else None


def extract_ces_app_names(obj: Any) -> list[str]:
    """Finds unique CES app resource names referenced inside any JSON tree."""
    found: set[str] = set()
    ces_re = re.compile(
        r"(projects/[^/]+/locations/[^/]+/apps/[^/\s}\"']+)(?:/|\b|$)")

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            found.update(ces_re.findall(node))
        elif isinstance(node, dict):
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return sorted(found)


def _walk_strings(node: Any, path: str = "") -> list[tuple[str, str]]:
    """Yields ``(json_path, string_value)`` pairs from nested dict/list."""
    results: list[tuple[str, str]] = []
    if isinstance(node, str):
        results.append((path, node))
    elif isinstance(node, dict):
        for k, v in node.items():
            sub_path = f"{path}.{k}" if path else k
            results.extend(_walk_strings(v, sub_path))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            results.extend(_walk_strings(item, f"{path}[{idx}]"))
    return results


def _classify_reference(val: str) -> Optional[str]:
    """Returns the external reference kind for ``val``, or None."""
    for kind, pattern in _RESOURCE_PATTERNS:
        if pattern.match(val):
            return kind
    return None


def extract_nested_workflow_refs(workflow: dict[str, Any]) -> set[str]:
    """Extracts child workflow resource names from ``NESTED_WORKFLOW`` steps."""
    refs: set[str] = set()
    for step in workflow.get("steps", []) or []:
        if not isinstance(step, dict):
            continue
        nested = (step.get("nestedWorkflow") or step.get("nested_workflow"))
        if isinstance(nested, dict):
            child = (nested.get("workflow") or
                     nested.get("companionAgentWorkflow") or
                     nested.get("companion_agent_workflow"))
            if isinstance(child, str) and child:
                refs.add(child)
    for _, val in _walk_strings(workflow.get("steps", [])):
        refs.update(_WORKFLOW_NAME_RE.findall(val))
    own_name = workflow.get("name", "")
    refs.discard(own_name)
    return refs


def sort_workflows_topologically(
    workflows: list[dict[str, Any]],) -> list[dict[str, Any]]:
    """Orders CompanionAgentWorkflows so child workflows appear before parents.

    Args:
        workflows: List of workflow resource dictionaries.

    Returns:
        Topologically ordered list preserving input order for ties and
        deterministically breaking unexpected cycles.
    """
    if len(workflows) <= 1:
        return list(workflows)

    by_name: dict[str, int] = {}
    for idx, wf in enumerate(workflows):
        name = wf.get("name", "")
        if isinstance(name, str) and name and name not in by_name:
            by_name[name] = idx

    # deps[parent_idx] = set of child indices inside this list
    deps: dict[int, set[int]] = {i: set() for i in range(len(workflows))}
    dependents: dict[int, list[int]] = {i: [] for i in range(len(workflows))}
    for idx, wf in enumerate(workflows):
        for child_name in extract_nested_workflow_refs(wf):
            child_idx = by_name.get(child_name)
            if child_idx is not None and child_idx != idx:
                if child_idx not in deps[idx]:
                    deps[idx].add(child_idx)
                    dependents[child_idx].append(idx)

    remaining = set(range(len(workflows)))
    ordered: list[dict[str, Any]] = []
    while remaining:
        ready = sorted(i for i in remaining if not deps[i])
        if not ready:
            # Break cycle cleanly by picking lowest remaining original index.
            ready = [min(remaining)]
        chosen = ready[0]
        remaining.remove(chosen)
        ordered.append(workflows[chosen])
        for parent_idx in dependents[chosen]:
            deps[parent_idx].discard(chosen)

    return ordered


def resolve_non_colliding_id(base_id: str, existing_ids: set[str]) -> str:
    """Returns ``base_id`` or ``{base_id}-copyN`` unused in ``existing_ids``."""
    clean = (base_id or "resource").strip() or "resource"
    if clean not in existing_ids:
        return clean
    idx = 1
    while f"{clean}-copy{idx}" in existing_ids:
        idx += 1
    return f"{clean}-copy{idx}"


def extract_external_references(
    bundle: ConfigBundle,
    target_project: Optional[str] = None,
    target_location: Optional[str] = None,
) -> list[ExternalReference]:
    """Scans all resources in a bundle for external GCP resource references.

    Args:
        bundle: Exported configuration bundle.
        target_project: Optional target project used to compute
            ``suggested_target``.
        target_location: Optional target location used to compute
            ``suggested_target``.

    Returns:
        Deduplicated list of ``ExternalReference`` entries sorted by kind/name.
    """
    src_project = bundle.manifest.source_project
    src_location = bundle.manifest.source_location
    bundled_ces_apps = {
        app.get("name", "") for app in bundle.ces_apps if app.get("name")
    }

    all_resources: list[tuple[str, Any, bool]] = [
        (r.get("name") or get_display_name(r), r, False) for r in (
            *bundle.profiles,
            *bundle.companion_agents,
            *bundle.workflows,
            *bundle.generators,
            *bundle.tools,
            *(kb.knowledge_base for kb in bundle.knowledge_bases),
            *(doc for kb in bundle.knowledge_bases for doc in kb.documents),
        )
    ]
    for app in bundle.ces_apps:
        app_owner = app.get("name") or get_display_name(app)
        app_nodes: list[Any] = [
            *(app.get("tools") or []),
            *(app.get("toolsets") or []),
        ]
        for _, parsed_json in _iter_ces_archive_json(app.get("appContent", "")):
            app_nodes.append(parsed_json)
        for node in app_nodes:
            all_resources.append((app_owner, node, True))

    seen: set[tuple[str, str, str]] = set()
    refs: list[ExternalReference] = []

    for owner, res, from_ces_app in all_resources:
        for field_path, val in _walk_strings(res):
            if field_path == "name":
                continue
            candidates: list[tuple[Optional[str], str]] = []
            matched_whole = False
            if not _INTERNAL_DF_RE.match(val):
                kind = _classify_reference(val)
                if kind is not None:
                    candidates.append((kind, val))
                    matched_whole = True
            if not matched_whole:
                covered_spans: list[tuple[int, int]] = []
                for emb_kind, emb_pat in _EMBEDDED_REF_PATTERNS:
                    for m in emb_pat.finditer(val):
                        span = m.span()
                        if any(s <= span[0] and span[1] <= e
                               for s, e in covered_spans):
                            continue
                        covered_spans.append(span)
                        candidates.append((emb_kind, m.group(0)))
            for raw_tag in _INLINE_TOOL_TAG_RE.findall(val):
                tag_ref = raw_tag.strip()
                if not tag_ref:
                    continue
                tag_kind = _classify_reference(tag_ref) or "inline_tool_tag"
                candidates.append((tag_kind, tag_ref))

            for kind, target_val in candidates:
                if kind is None:
                    continue
                if kind == "ces_app" and target_val in bundled_ces_apps:
                    continue
                if (from_ces_app and
                        kind in ("ces_tool", "ces_toolset") and "/".join(
                            target_val.split("/")[:6]) in bundled_ces_apps):
                    continue
                key = (kind, target_val, owner)
                if key in seen:
                    continue
                seen.add(key)
                suggested = None
                if target_project:
                    suggested = rewrite_reference_string(
                        target_val,
                        src_project=src_project,
                        src_location=src_location,
                        dst_project=target_project,
                        dst_location=target_location or src_location,
                    )
                refs.append(
                    ExternalReference(
                        kind=kind,
                        source_name=target_val,
                        referenced_by=owner,
                        suggested_target=suggested,
                    ))

    refs.sort(key=lambda r: (r.kind, r.source_name, r.referenced_by))
    return refs


def rewrite_reference_string(
    value: str,
    src_project: str,
    src_location: str,
    dst_project: str,
    dst_location: str,
    id_map: Optional[dict[str, str]] = None,
    mapping: Optional[MappingConfig] = None,
) -> str:
    """Rewrites a single string value across projects/locations and ID maps.

    Precedence:
    1. Exact match in ``mapping.resource_map``
    2. Exact match in runtime ``id_map`` (previously imported resources)
    3. Prefix match in ``mapping.ces_app_map``
    4. Exact ``projects/{src_project}/locations/{src_location}/...`` rewrite
    5. Project-only ``projects/{src_project}/...`` rewrite (topics, global refs)
    6. ``mapping.string_replacements`` substring substitutions
    """
    if mapping and value in mapping.resource_map:
        return expand_env_vars(mapping.resource_map[value])

    if id_map and value in id_map:
        return id_map[value]

    if id_map:
        for src_res, dst_res in id_map.items():
            if value.startswith(f"{src_res}/"):
                suffix = value[len(src_res):]
                return f"{dst_res}{suffix}"

    if mapping:
        for src_app, dst_app in mapping.ces_app_map.items():
            if value == src_app or value.startswith(f"{src_app}/"):
                suffix = value[len(src_app):]
                return f"{expand_env_vars(dst_app)}{suffix}"

    out = value
    # Replace embedded resource paths inside prose/schemas (e.g. guidance text).
    if mapping:
        for src_res, dst_res in sorted(mapping.resource_map.items(),
                                       key=lambda kv: -len(kv[0])):
            if src_res in out:
                out = out.replace(src_res, expand_env_vars(dst_res))
        for src_app, dst_app in sorted(mapping.ces_app_map.items(),
                                       key=lambda kv: -len(kv[0])):
            if src_app in out:
                out = out.replace(src_app, expand_env_vars(dst_app))
    if id_map:
        for src_res, dst_res in sorted(id_map.items(),
                                       key=lambda kv: -len(kv[0])):
            if src_res in out:
                out = out.replace(src_res, dst_res)

    if src_project and dst_project:
        src_loc_prefix = f"projects/{src_project}/locations/{src_location}/"
        dst_loc_prefix = f"projects/{dst_project}/locations/{dst_location}/"
        if src_loc_prefix in out:
            out = out.replace(src_loc_prefix, dst_loc_prefix)

        src_proj_prefix = f"projects/{src_project}/"
        dst_proj_prefix = f"projects/{dst_project}/"
        if src_proj_prefix in out:
            out = out.replace(src_proj_prefix, dst_proj_prefix)

    if mapping:
        for old_str, new_str in mapping.string_replacements.items():
            if old_str in out:
                out = out.replace(old_str, expand_env_vars(new_str))

    return out


def strip_read_only_fields(obj: Any, depth: int = 0) -> Any:
    """Recursively strips output-only fields from a resource dict."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if k in READ_ONLY_FIELDS:
                continue
            if depth == 0 and k in TOP_LEVEL_READ_ONLY_FIELDS:
                continue
            cleaned[k] = strip_read_only_fields(v, depth=depth + 1)
        return cleaned
    if isinstance(obj, list):
        return [strip_read_only_fields(item, depth=depth + 1) for item in obj]
    return obj


def _set_dot_path(root: dict[str, Any], dot_path: str, value: Any) -> None:
    """Sets a nested dictionary key using dot-separated path notation."""
    parts = [p for p in dot_path.split(".") if p]
    if not parts:
        return
    cur = root
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def rewrite_resource_payload(
    resource: dict[str, Any],
    src_project: str,
    src_location: str,
    dst_project: str,
    dst_location: str,
    id_map: Optional[dict[str, str]] = None,
    mapping: Optional[MappingConfig] = None,
    strip_readonly: bool = True,
) -> dict[str, Any]:
    """Rewrites all references inside a resource and strips output-only fields.

    Args:
        resource: Original exported resource dictionary.
        src_project: Source GCP project ID.
        src_location: Source GCP location.
        dst_project: Target GCP project ID.
        dst_location: Target GCP location.
        id_map: Runtime map of ``source_resource_name -> target_resource_name``.
        mapping: User-provided environment mapping overrides.
        strip_readonly: Whether to strip output-only fields (``name``,
            ``createTime``, etc.).

    Returns:
        New rewritten resource dictionary ready for target API calls.
    """
    source_name = resource.get("name", "")
    cloned = copy.deepcopy(resource)

    def _rewrite_node(node: Any) -> Any:
        if isinstance(node, str):
            return rewrite_reference_string(
                node,
                src_project=src_project,
                src_location=src_location,
                dst_project=dst_project,
                dst_location=dst_location,
                id_map=id_map,
                mapping=mapping,
            )
        if isinstance(node, dict):
            return {k: _rewrite_node(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_rewrite_node(item) for item in node]
        return node

    rewritten: dict[str, Any] = _rewrite_node(cloned)

    if mapping and source_name in mapping.secret_overrides:
        for dot_path, raw_val in mapping.secret_overrides[source_name].items():
            expanded = (expand_env_vars(raw_val)
                        if isinstance(raw_val, str) else raw_val)
            _set_dot_path(rewritten, dot_path, expanded)

    if strip_readonly:
        rewritten = strip_read_only_fields(rewritten)

    return rewritten


_SENTINEL = object()


def _get_dot_path(root: dict[str, Any], dot_path: str) -> Any:
    """Gets a nested value by dot-path, returning ``_SENTINEL`` if missing."""
    cur: Any = root
    for part in [p for p in dot_path.split(".") if p]:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return _SENTINEL
    return cur


def _delete_dot_path(root: dict[str, Any], dot_path: str) -> None:
    """Deletes a nested dictionary key by dot-path if present."""
    parts = [p for p in dot_path.split(".") if p]
    if not parts:
        return
    cur: Any = root
    for part in parts[:-1]:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return
    if isinstance(cur, dict):
        cur.pop(parts[-1], None)


def apply_preserve_target_fields(
    desired: dict[str, Any],
    existing: dict[str, Any],
    preserve_fields: list[str],
) -> None:
    """Copies ``preserve_fields`` from ``existing`` onto ``desired``."""
    for dot_path in preserve_fields:
        existing_val = _get_dot_path(existing, dot_path)
        if existing_val is _SENTINEL:
            _delete_dot_path(desired, dot_path)
        else:
            _set_dot_path(desired, dot_path, copy.deepcopy(existing_val))


def detect_residual_references(
    payload: dict[str, Any],
    src_project: str,
    dst_project: str,
    bundled_ces_apps: Optional[set[str]] = None,
    mapping: Optional[MappingConfig] = None,
) -> list[tuple[str, str, str]]:
    """Finds residual source-project paths or unresolved ``{@TOOL: ...}`` tags.

    Returns:
        List of ``(code, json_path, message)`` tuples.
    """
    findings: list[tuple[str, str, str]] = []
    mapped_ces = set(bundled_ces_apps or ())
    if mapping:
        mapped_ces.update(mapping.ces_app_map.keys())
        mapped_ces.update(mapping.ces_app_map.values())

    for field_path, val in _walk_strings(payload):
        for raw_tag in _INLINE_TOOL_TAG_RE.findall(val):
            tag_ref = raw_tag.strip()
            if src_project and src_project != dst_project:
                if f"projects/{src_project}/" in tag_ref:
                    findings.append((
                        "UNRESOLVED_TOOL_TAG",
                        field_path,
                        f"Inline tool tag '{{@TOOL: {tag_ref}}}' still "
                        f"references source project '{src_project}'.",
                    ))
                    continue
            if not tag_ref.startswith("projects/") and not (
                    mapping and (tag_ref in mapping.resource_map or
                                 tag_ref in mapping.string_replacements)):
                findings.append((
                    "UNRESOLVED_TOOL_TAG",
                    field_path,
                    f"Inline tool tag '{{@TOOL: {tag_ref}}}' is not a full "
                    "resource name and has no mapping entry.",
                ))

        if (src_project and src_project != dst_project and
                f"projects/{src_project}/" in val):
            findings.append((
                "RESIDUAL_SOURCE_PROJECT_REF",
                field_path,
                f"Field '{field_path}' still references source project "
                f"'{src_project}': {val!r}",
            ))
    return findings


def rewrite_ces_app_content_zip(
    app_content_b64: str,
    src_project: str,
    src_location: str,
    dst_project: str,
    dst_location: str,
    id_map: Optional[dict[str, str]] = None,
    mapping: Optional[MappingConfig] = None,
) -> tuple[str, int]:
    """Rewrites embedded references inside a base64 CES ``exportApp`` ZIP.

    Returns:
        Tuple ``(rewritten_b64, rewritten_file_count)``. Falls back to original
        ``app_content_b64`` if content is empty or not a valid ZIP archive.
    """
    if not app_content_b64:
        return app_content_b64, 0
    try:
        raw_bytes = base64.b64decode(app_content_b64, validate=True)
    except (ValueError, UnicodeDecodeError):
        return app_content_b64, 0
    if not zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        return app_content_b64, 0

    changed_files = 0
    out_buf = io.BytesIO()
    text_exts = (".json", ".yaml", ".yml", ".txt", ".md")
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zin, zipfile.ZipFile(
            out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename.lower().endswith(text_exts):
                try:
                    original_text = data.decode("utf-8")
                    rewritten_text = rewrite_reference_string(
                        original_text,
                        src_project=src_project,
                        src_location=src_location,
                        dst_project=dst_project,
                        dst_location=dst_location,
                        id_map=id_map,
                        mapping=mapping,
                    )
                    if rewritten_text != original_text:
                        changed_files += 1
                    data = rewritten_text.encode("utf-8")
                except UnicodeDecodeError:
                    pass
            zout.writestr(info, data)
    return base64.b64encode(out_buf.getvalue()).decode("ascii"), changed_files


def clear_unresolved_references(
    payload: Any,
    src_project: str,
    dst_project: str,
    mapping: Optional[MappingConfig] = None,
) -> list[str]:
    """Strips unresolved source-project refs and unmapped ``{@TOOL}`` tags.

    Returns:
        Descriptions of cleared fields/tags for warning reporting.
    """
    cleared: list[str] = []

    def _clean(node: Any, path: str = "") -> Any:
        if isinstance(node, str):
            out = node

            def _replace_tag(match: re.Match[str]) -> str:
                tag_ref = match.group(1).strip()
                has_src = (src_project and src_project != dst_project and
                           f"projects/{src_project}/" in tag_ref)
                unmapped_short = (
                    not tag_ref.startswith("projects/") and
                    not (mapping and (tag_ref in mapping.resource_map or
                                      tag_ref in mapping.string_replacements)))
                if has_src or unmapped_short:
                    label = path or "<str>"
                    cleared.append(f"{label}: {{@TOOL: {tag_ref}}}")
                    return tag_ref.split("/")[-1]
                return match.group(0)

            out = _INLINE_TOOL_TAG_RE.sub(_replace_tag, out)
            if (src_project and src_project != dst_project and
                    f"projects/{src_project}/" in out and
                    out.startswith("projects/")):
                label = path or "<str>"
                cleared.append(f"{label}: {out}")
                return ""
            return out
        if isinstance(node, dict):
            new_dict: dict[str, Any] = {}
            for k, v in node.items():
                sub = f"{path}.{k}" if path else k
                cleaned_val = _clean(v, sub)
                if isinstance(v, str) and v and cleaned_val == "":
                    # Omit empty cleared resource reference string fields.
                    continue
                new_dict[k] = cleaned_val
            return new_dict
        if isinstance(node, list):
            new_list: list[Any] = []
            for idx, item in enumerate(node):
                cleaned_item = _clean(item, f"{path}[{idx}]")
                if isinstance(item, str) and item and cleaned_item == "":
                    continue
                new_list.append(cleaned_item)
            return new_list
        return node

    result = _clean(payload)
    if isinstance(payload, dict) and isinstance(result, dict):
        payload.clear()
        payload.update(result)
    return cleared


def compute_update_mask(payload: dict[str, Any]) -> list[str]:
    """Computes a sorted Google FieldMask list from top-level mutable keys."""
    excluded = READ_ONLY_FIELDS | TOP_LEVEL_READ_ONLY_FIELDS
    return sorted(k for k in payload.keys() if k not in excluded)


def _collect_ces_tool_flags(node: Any) -> tuple[bool, set[str]]:
    """Detects nested AgentTool trees and OpenApiTool/ConnectorTool specs."""
    has_agent_tool = False
    legacy_types: set[str] = set()

    def _walk(obj: Any) -> None:
        nonlocal has_agent_tool
        if isinstance(obj, dict):
            if ("agentTool" in obj or "agent_tool" in obj or
                    str(obj.get("toolType", "")).upper() == "AGENT_TOOL"):
                has_agent_tool = True
            if "openApiTool" in obj or "open_api_tool" in obj:
                legacy_types.add("OpenApiTool")
            if ("connectorTool" in obj or "connector_tool" in obj or
                    "connectorSpec" in obj or "connector_spec" in obj):
                legacy_types.add("ConnectorTool")
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(node)
    return has_agent_tool, legacy_types


def _iter_ces_archive_json(app_content_b64: str) -> list[tuple[str, Any]]:
    """Parses JSON entries inside a base64 CES ``exportApp`` ZIP if valid."""
    if not app_content_b64:
        return []
    try:
        raw_bytes = base64.b64decode(app_content_b64, validate=True)
    except (ValueError, UnicodeDecodeError):
        return []
    if not zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        return []
    parsed: list[tuple[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        for info in zf.infolist():
            if not info.filename.lower().endswith(".json"):
                continue
            try:
                parsed.append(
                    (info.filename,
                     json.loads(zf.read(info.filename).decode("utf-8"))))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
    return parsed


def detect_preflight_warnings(
    bundle: ConfigBundle,
    target_project: str,
    target_location: str,
    mapping: Optional[MappingConfig] = None,
    strict_refs: bool = False,
    allow_unresolved_refs: bool = False,
) -> list[BundleWarning]:
    """Inspects a bundle for redacted secrets, region mismatches, and gaps.

    Args:
        bundle: Bundle being planned/imported.
        target_project: Destination GCP project ID.
        target_location: Destination GCP location.
        mapping: Optional environment mapping overrides.
        strict_refs: If True, escalate unmapped external references and
            unresolved ``{@TOOL: ...}`` tags to errors.
        allow_unresolved_refs: If True, keep unresolved references as warnings
            (to be cleared at import time).

    Returns:
        List of ``BundleWarning`` advisories.
    """
    warnings: list[BundleWarning] = []
    mapping = mapping or MappingConfig()
    src_project = bundle.manifest.source_project
    src_location = bundle.manifest.source_location

    # 1. Check Tools for redacted authentication secrets
    secret_checks = (
        ("openApiSpec.authentication.apiKeyConfig.apiKey",
         ("openApiSpec", "authentication", "apiKeyConfig", "apiKey")),
        ("openApiSpec.authentication.oauthConfig.clientSecret",
         ("openApiSpec", "authentication", "oauthConfig", "clientSecret")),
        ("openApiSpec.authentication.bearerTokenConfig.token",
         ("openApiSpec", "authentication", "bearerTokenConfig", "token")),
    )
    for tool in bundle.tools:
        tool_name = tool.get("name") or get_display_name(tool)
        overrides = mapping.secret_overrides.get(tool_name, {})
        for dot_path, key_chain in secret_checks:
            parent_obj: Any = tool
            for k in key_chain[:-1]:
                if isinstance(parent_obj, dict):
                    parent_obj = parent_obj.get(k)
                else:
                    parent_obj = None
                    break
            if isinstance(parent_obj, dict):
                val = parent_obj.get(key_chain[-1], "")
                if (dot_path not in overrides and
                    (not val or "REDACTED" in str(val).upper() or
                     val == "****")):
                    warnings.append(
                        BundleWarning(
                            severity="warning",
                            resource_name=tool_name,
                            code="REDACTED_SECRET",
                            message=(
                                f"Tool authentication field '{dot_path}' is "
                                "empty or redacted by the API. Supply a value "
                                "via secret_overrides in mapping.json (e.g. "
                                "'${ENV_VAR}')."),
                        ))

    strict_sev = "error" if (strict_refs and
                             not allow_unresolved_refs) else "warning"

    # 2. Check Knowledge Base GCS URIs
    for kb_entry in bundle.knowledge_bases:
        kb_name = kb_entry.knowledge_base.get("name") or get_display_name(
            kb_entry.knowledge_base)
        for doc in kb_entry.documents:
            uri = doc.get("contentUri", "")
            if isinstance(uri, str) and uri.startswith("gs://"):
                rewritten_uri = rewrite_reference_string(
                    uri,
                    src_project=src_project,
                    src_location=src_location,
                    dst_project=target_project,
                    dst_location=target_location,
                    mapping=mapping,
                )
                if (src_project and src_project in rewritten_uri and
                        src_project != target_project):
                    suggested_dst = rewritten_uri.replace(
                        src_project, target_project, 1)
                    cp_cmd = (f"gcloud storage cp {shlex.quote(uri)} "
                              f"{shlex.quote(suggested_dst)}")
                    warnings.append(
                        BundleWarning(
                            severity=strict_sev,
                            resource_name=doc.get("name") or kb_name,
                            code="SOURCE_GCS_URI",
                            message=(
                                f"Document contentUri '{uri}' still references "
                                f"source project '{src_project}'. Ensure "
                                "target Dialogflow service agent has GCS read "
                                f"access, or copy & remap via "
                                f"string_replacements (e.g. `{cp_cmd}`)."),
                        ))

    # 3. Check external references & regional alignment (Anti-Frankenstein)
    bundled_ces_apps = {
        app.get("name", "") for app in bundle.ces_apps if app.get("name")
    }
    ext_refs = extract_external_references(bundle,
                                           target_project=target_project,
                                           target_location=target_location)
    for ref in ext_refs:
        if ref.kind == "gcs_uri":
            continue
        in_bundled_ces = (ref.kind in ("ces_tool", "ces_toolset") and "/".join(
            ref.source_name.split("/")[:6]) in bundled_ces_apps)
        mapped = (
            in_bundled_ces or ref.source_name in mapping.resource_map or
            ref.source_name in mapping.string_replacements or
            any(ref.source_name == app or ref.source_name.startswith(f"{app}/")
                for app in mapping.ces_app_map))
        target_ref = rewrite_reference_string(
            ref.source_name,
            src_project=src_project,
            src_location=src_location,
            dst_project=target_project,
            dst_location=target_location,
            mapping=mapping,
        )
        ref_loc = get_resource_location(target_ref)
        if (ref_loc and target_location != "global" and
                ref_loc != target_location and ref_loc != "global"):
            warnings.append(
                BundleWarning(
                    severity="warning",
                    resource_name=ref.referenced_by,
                    code="CROSS_REGION_REF",
                    message=(f"External {ref.kind} '{target_ref}' resides in "
                             f"location '{ref_loc}', which differs from target "
                             f"location '{target_location}'."),
                ))
        if ref.kind == "inline_tool_tag" and not mapped:
            warnings.append(
                BundleWarning(
                    severity=strict_sev,
                    resource_name=ref.referenced_by,
                    code="UNRESOLVED_TOOL_TAG",
                    message=(f"Inline tool tag '{{@TOOL: {ref.source_name}}}' "
                             "could not be resolved; add a mapping in "
                             "mapping.json or pass --allow-unresolved-refs."),
                ))
        elif not mapped and src_project != target_project:
            warnings.append(
                BundleWarning(
                    severity=strict_sev,
                    resource_name=ref.referenced_by,
                    code="UNMAPPED_EXTERNAL_REF",
                    message=
                    (f"External {ref.kind} '{ref.source_name}' has no "
                     "explicit mapping in mapping.json; auto-rewritten to "
                     f"'{target_ref}'. Verify it exists in '{target_project}'."
                    ),
                ))

        if ref.kind in ("secret", "secret_version"):
            warnings.append(
                BundleWarning(
                    severity="warning",
                    resource_name=ref.referenced_by,
                    code="SECRET_MANAGER_IAM_CHECK",
                    message=(
                        f"Secret reference '{target_ref}' requires "
                        "'roles/secretmanager.secretAccessor' for the target "
                        f"CES service agent in '{target_project}' "
                        "(service-<project_number>@gcp-sa-ces."
                        "iam.gserviceaccount.com)."),
                ))
        elif ref.kind == "service_directory" and src_project != target_project:
            warnings.append(
                BundleWarning(
                    severity="warning",
                    resource_name=ref.referenced_by,
                    code="SERVICE_DIRECTORY_IAM_CHECK",
                    message=(
                        f"Service Directory endpoint '{target_ref}' may "
                        "require 'roles/servicedirectory.pscAuthorizedService' "
                        f"for the target CES service agent in "
                        f"'{target_project}' on the VPC host project."),
                ))
        elif ref.kind in ("inspect_template", "deidentify_template"):
            warnings.append(
                BundleWarning(
                    severity="warning",
                    resource_name=ref.referenced_by,
                    code="DLP_TEMPLATE_CHECK",
                    message=(
                        f"DLP template '{target_ref}' must exist and remain "
                        f"accessible in '{target_project}' (stale or deleted "
                        "templates break content redaction)."),
                ))

    # 4. Check for non-portable SuggestionFeature types on profiles
    for prof in bundle.profiles:
        prof_name = prof.get("name") or get_display_name(prof)
        haa = prof.get("humanAgentAssistantConfig", {})
        for cfg_key in ("humanAgentSuggestionConfig",
                        "endUserSuggestionConfig"):
            cfg = haa.get(cfg_key)
            if not isinstance(cfg, dict):
                continue
            for fc in cfg.get("featureConfigs", []) or []:
                ftype = (fc.get("suggestionFeature", {}) if isinstance(
                    fc, dict) else {}).get("type")
                if ftype in NON_PORTABLE_SUGGESTION_FEATURES:
                    warnings.append(
                        BundleWarning(
                            severity="warning",
                            resource_name=prof_name,
                            code="UNSUPPORTED_SUGGESTION_FEATURE",
                            message=(
                                f"Profile contains suggestionFeature '{ftype}' "
                                "which public v2beta1 create/patch may reject. "
                                "Pass --strip-unsupported-features to omit it."
                            ),
                        ))

    if bundle.manifest.workflows_status == "unavailable":
        src_scope = f"projects/{src_project}/locations/{src_location}"
        warnings.append(
            BundleWarning(
                severity="warning",
                resource_name=src_scope,
                code="WORKFLOWS_UNAVAILABLE_ON_SOURCE",
                message=(
                    "companionAgentWorkflows endpoint returned HTTP 404 / "
                    "UNIMPLEMENTED on source project (not allowlisted); no "
                    "workflows were exported."),
            ))

    # 5. Inspect CES apps (tools, toolsets, appContent ZIP) & Connector tools
    for tool in bundle.tools:
        t_name = tool.get("name") or get_display_name(tool)
        _, legacy = _collect_ces_tool_flags(tool)
        if legacy:
            legacy_str = ", ".join(sorted(legacy))
            warnings.append(
                BundleWarning(
                    severity="warning",
                    resource_name=t_name,
                    code="CES_LEGACY_TOOL_TYPE",
                    message=(f"Tool '{t_name}' uses {legacy_str} "
                             "which may require re-authorization or fail in "
                             "restricted target projects."),
                ))

    for app in bundle.ces_apps:
        app_name = app.get("name") or get_display_name(app)
        nodes: list[Any] = []
        nodes.extend(app.get("tools") or [])
        nodes.extend(app.get("toolsets") or [])
        for _, parsed_json in _iter_ces_archive_json(app.get("appContent", "")):
            nodes.append(parsed_json)
        has_agent_tool, legacy_types = _collect_ces_tool_flags(nodes)
        if has_agent_tool:
            warnings.append(
                BundleWarning(
                    severity="warning",
                    resource_name=app_name,
                    code="CES_NESTED_AGENT_TOOL",
                    message=(f"CES app '{app_name}' contains nested AgentTool "
                             "definitions; verify sub-agent and inner tool "
                             "references are mapped in mapping.json."),
                ))
        if legacy_types:
            legacy_str = ", ".join(sorted(legacy_types))
            warnings.append(
                BundleWarning(
                    severity="warning",
                    resource_name=app_name,
                    code="CES_LEGACY_TOOL_TYPE",
                    message=(
                        f"CES app '{app_name}' contains legacy/restricted "
                        f"{legacy_str} tool definitions "
                        "which may be blocked on importApp or require target "
                        "integration setup."),
                ))

    return warnings


def strip_unsupported_profile_features(payload: dict[str, Any]) -> list[str]:
    """Removes non-portable SuggestionFeature entries from a profile payload.

    Args:
        payload: Rewritten ConversationProfile dictionary (mutated in place).

    Returns:
        List of removed feature type names.
    """
    removed: list[str] = []
    haa = payload.get("humanAgentAssistantConfig")
    if not isinstance(haa, dict):
        return removed
    for cfg_key in ("humanAgentSuggestionConfig", "endUserSuggestionConfig"):
        cfg = haa.get(cfg_key)
        if not isinstance(cfg, dict):
            continue
        fcs = cfg.get("featureConfigs")
        if not isinstance(fcs, list):
            continue
        kept: list[Any] = []
        for fc in fcs:
            ftype = (fc.get("suggestionFeature", {})
                     if isinstance(fc, dict) else {}).get("type")
            if ftype in NON_PORTABLE_SUGGESTION_FEATURES:
                removed.append(str(ftype))
            else:
                kept.append(fc)
        cfg["featureConfigs"] = kept
    return removed


def canonicalize_for_diff(
    resource: dict[str, Any],
    src_project: str,
    src_location: str,
    dst_project: str,
    dst_location: str,
    id_map: Optional[dict[str, str]] = None,
    mapping: Optional[MappingConfig] = None,
    project_number: Optional[str] = None,
) -> dict[str, Any]:
    """Normalizes a resource for cross-project semantic diff comparison."""
    normalized = rewrite_resource_payload(
        resource,
        src_project=src_project,
        src_location=src_location,
        dst_project=dst_project,
        dst_location=dst_location,
        id_map=id_map,
        mapping=mapping,
        strip_readonly=True,
    )
    if project_number and dst_project and project_number != dst_project:
        normalized = rewrite_resource_payload(
            normalized,
            src_project=project_number,
            src_location=dst_location,
            dst_project=dst_project,
            dst_location=dst_location,
            strip_readonly=True,
        )
    return normalized


def diff_dicts(
    desired: dict[str, Any],
    existing: dict[str, Any],
    prefix: str = "",
) -> list[str]:
    """Returns a sorted list of dot-paths whose values differ."""
    changed: list[str] = []
    all_keys = sorted(set(desired.keys()) | set(existing.keys()))
    for key in all_keys:
        path = f"{prefix}.{key}" if prefix else key
        in_desired = key in desired
        in_existing = key in existing
        if in_desired != in_existing:
            changed.append(path)
            continue
        v1 = desired[key]
        v2 = existing[key]
        if isinstance(v1, dict) and isinstance(v2, dict):
            changed.extend(diff_dicts(v1, v2, prefix=path))
        elif v1 != v2:
            changed.append(path)
    return changed


_DEFAULT_SHARED_SILENT_THINKING_PREFIX = "For instruction {{instruction_id}}"


def diff_canonical_resources(
    desired: dict[str, Any],
    existing: dict[str, Any],
) -> list[str]:
    """Diffs canonicalized payloads while ignoring server-injected defaults."""
    d_ctx = desired.get("agentCoachingContext")
    e_ctx = existing.get("agentCoachingContext")
    if (isinstance(d_ctx, dict) and isinstance(e_ctx, dict) and
            "sharedSilentThinking" not in d_ctx and
            str(e_ctx.get(
                "sharedSilentThinking",
                "")).startswith(_DEFAULT_SHARED_SILENT_THINKING_PREFIX)):
        existing = dict(existing)
        trimmed_ctx = dict(e_ctx)
        trimmed_ctx.pop("sharedSilentThinking", None)
        existing["agentCoachingContext"] = trimmed_ctx
    return diff_dicts(desired, existing)


def format_resource_slug(resource: dict[str, Any]) -> str:
    """Creates a filesystem-safe filename slug for a resource."""
    res_id = get_resource_id(resource) or "item"
    label = get_display_name(resource)
    safe_label = re.sub(r"[^a-zA-Z0-9._-]+", "-", label).strip("-").lower()
    if safe_label and safe_label != res_id.lower():
        return f"{res_id}__{safe_label[:48]}"
    return res_id
