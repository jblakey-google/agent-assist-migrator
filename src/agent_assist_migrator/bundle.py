"""Bundle serialization, deserialization, and mapping file utilities."""

from __future__ import annotations

from dataclasses import asdict
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
from typing import Any, Optional, Union

from agent_assist_migrator.models import (
    BundleManifest,
    BundleWarning,
    ConfigBundle,
    ConflictDecision,
    ExternalReference,
    IdMap,
    KnowledgeBaseEntry,
    MappingConfig,
)
from agent_assist_migrator.rewriter import (
    extract_external_references,
    format_resource_slug,
    rewrite_reference_string,
)


def _write_json(path: Path, data: Any) -> None:
    """Writes pretty-printed UTF-8 JSON to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def _read_json(path: Path) -> Any:
    """Reads UTF-8 JSON from disk."""
    return json.loads(path.read_text(encoding="utf-8"))


def bundle_to_dict(bundle: ConfigBundle) -> dict[str, Any]:
    """Converts a ``ConfigBundle`` into a JSON-serializable dictionary."""
    return {
        "manifest": asdict(bundle.manifest),
        "knowledge_bases": [{
            "knowledge_base": entry.knowledge_base,
            "documents": entry.documents,
        } for entry in bundle.knowledge_bases],
        "tools": bundle.tools,
        "ces_apps": bundle.ces_apps,
        "workflows": bundle.workflows,
        "generators": bundle.generators,
        "companion_agents": bundle.companion_agents,
        "profiles": bundle.profiles,
    }


def bundle_from_dict(data: dict[str, Any]) -> ConfigBundle:
    """Reconstructs a ``ConfigBundle`` from a parsed JSON dictionary."""
    raw_manifest = data.get("manifest", {})
    manifest = BundleManifest(
        schema_version=raw_manifest.get("schema_version", "1.0"),
        source_project=raw_manifest.get("source_project", ""),
        source_location=raw_manifest.get("source_location", "global"),
        exported_at=raw_manifest.get("exported_at", ""),
        root_profiles=list(raw_manifest.get("root_profiles", [])),
        counts=dict(raw_manifest.get("counts", {})),
        external_references=[
            ExternalReference(**item)
            for item in raw_manifest.get("external_references", [])
        ],
        warnings=[
            BundleWarning(**item) for item in raw_manifest.get("warnings", [])
        ],
        workflows_status=raw_manifest.get("workflows_status", "unknown"),
    )

    kb_entries: list[KnowledgeBaseEntry] = []
    for raw_kb in data.get("knowledge_bases", []):
        if "knowledge_base" in raw_kb:
            kb_entries.append(
                KnowledgeBaseEntry(
                    knowledge_base=raw_kb["knowledge_base"],
                    documents=list(raw_kb.get("documents", [])),
                ))
        else:
            kb_entries.append(KnowledgeBaseEntry(knowledge_base=raw_kb))

    return ConfigBundle(
        manifest=manifest,
        knowledge_bases=kb_entries,
        tools=list(data.get("tools", [])),
        ces_apps=list(data.get("ces_apps", [])),
        workflows=list(data.get("workflows", [])),
        generators=list(data.get("generators", [])),
        companion_agents=list(data.get("companion_agents", [])),
        profiles=list(data.get("profiles", [])),
    )


def save_bundle(bundle: ConfigBundle, output_path: Path) -> Path:
    """Saves a ``ConfigBundle`` either as a directory or single JSON file.

    Args:
        bundle: Bundle to persist.
        output_path: Destination directory or ``.json`` file path.

    Returns:
        Resolved destination path.
    """
    if output_path.suffix.lower() == ".json":
        _write_json(output_path, bundle_to_dict(bundle))
        return output_path

    output_path.mkdir(parents=True, exist_ok=True)
    _write_json(output_path / "manifest.json", asdict(bundle.manifest))

    sections: list[tuple[str, list[dict[str, Any]]]] = [
        ("tools", bundle.tools),
        ("ces_apps", bundle.ces_apps),
        ("workflows", bundle.workflows),
        ("generators", bundle.generators),
        ("companion_agents", bundle.companion_agents),
        ("profiles", bundle.profiles),
    ]
    for dirname, items in sections:
        sec_dir = output_path / dirname
        sec_dir.mkdir(parents=True, exist_ok=True)
        for stale in sec_dir.glob("*.json"):
            stale.unlink()
        for idx, item in enumerate(items):
            slug = format_resource_slug(item) or f"item-{idx}"
            target_file = sec_dir / f"{slug}.json"
            if target_file.exists():
                target_file = sec_dir / f"{slug}__{idx}.json"
            _write_json(target_file, item)

    kb_dir = output_path / "knowledge_bases"
    kb_dir.mkdir(parents=True, exist_ok=True)
    for stale in kb_dir.glob("*.json"):
        stale.unlink()
    for idx, entry in enumerate(bundle.knowledge_bases):
        slug = format_resource_slug(entry.knowledge_base) or f"kb-{idx}"
        _write_json(
            kb_dir / f"{slug}.json",
            {
                "knowledge_base": entry.knowledge_base,
                "documents": entry.documents,
            },
        )

    return output_path


def _load_dir_items(section_dir: Path) -> list[dict[str, Any]]:
    """Loads sorted JSON files from a bundle subdirectory."""
    if not section_dir.is_dir():
        return []
    return [_read_json(p) for p in sorted(section_dir.glob("*.json"))]


def _load_git_bundle(
    spec: str,
    repo_dir: Optional[Path] = None,
) -> ConfigBundle:
    """Loads a ``ConfigBundle`` read-only from ``git:<ref>[:<path>]``."""
    raw = spec[len("git:"):].strip()
    if not raw:
        raise ValueError("Empty git bundle spec; expected git:<ref>[:<path>].")
    if ":" in raw:
        ref, subpath = raw.split(":", 1)
        subpath = subpath.strip().lstrip("/")
    else:
        ref, subpath = raw, ""

    if not ref:
        raise ValueError(f"Missing git ref in {spec!r}.")
    if subpath and (".." in Path(subpath).parts):
        raise ValueError(f"Path traversal not allowed in git spec: {spec!r}")

    cwd = str(repo_dir) if repo_dir is not None else None
    verify = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0:
        err_msg = (verify.stderr or "").strip()
        hint = f" ({err_msg})" if err_msg else ""
        raise ValueError(
            f"Git ref {ref!r} does not resolve to a commit{hint}.")
    commit = verify.stdout.strip()

    cmd = ["git", "archive", "--format=tar", commit]
    if subpath:
        cmd.append(subpath)
    archive = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if archive.returncode != 0:
        err_msg = archive.stderr.decode("utf-8", "replace").strip()
        raise FileNotFoundError(
            f"Could not read {spec!r} from git: {err_msg or 'unknown error'}")

    with tempfile.TemporaryDirectory(prefix="aa_git_bundle_") as tmpdir:
        tmp_root = Path(tmpdir)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tf:
            for member in tf.getmembers():
                member_path = (tmp_root / member.name).resolve()
                if not str(member_path).startswith(str(tmp_root.resolve())):
                    raise ValueError(
                        f"Unsafe archive member path in {spec!r}: {member.name}"
                    )
            try:
                tf.extractall(tmp_root, filter="data")
            except TypeError:
                tf.extractall(tmp_root)
        target = (tmp_root / subpath) if subpath else tmp_root
        if not target.exists():
            raise FileNotFoundError(
                f"Path {subpath!r} not found at git commit {ref!r}.")
        return load_bundle(target)


def load_bundle(
    bundle_path: Union[Path, str],
    repo_dir: Optional[Path] = None,
) -> ConfigBundle:
    """Loads a ``ConfigBundle`` from a directory, ``.json`` file, or ``git:<ref>``.

    Args:
        bundle_path: Path to bundle directory, ``.json`` bundle file, or
            ``git:<ref>[:<subpath>]`` specification.
        repo_dir: Optional Git repository root when loading ``git:<ref>``.

    Returns:
        Loaded ``ConfigBundle``.

    Raises:
        FileNotFoundError: If ``bundle_path`` does not exist.
    """
    raw_str = str(bundle_path)
    if raw_str.startswith("git:"):
        return _load_git_bundle(raw_str, repo_dir=repo_dir)
    bundle_path = Path(bundle_path)
    if not bundle_path.exists():
        raise FileNotFoundError(f"Bundle path does not exist: {bundle_path}")

    if bundle_path.is_file():
        return bundle_from_dict(_read_json(bundle_path))

    manifest_path = bundle_path / "manifest.json"
    raw_manifest = _read_json(manifest_path) if manifest_path.exists() else {}

    kb_entries: list[KnowledgeBaseEntry] = []
    for raw_kb in _load_dir_items(bundle_path / "knowledge_bases"):
        if "knowledge_base" in raw_kb:
            kb_entries.append(
                KnowledgeBaseEntry(
                    knowledge_base=raw_kb["knowledge_base"],
                    documents=list(raw_kb.get("documents", [])),
                ))
        else:
            kb_entries.append(KnowledgeBaseEntry(knowledge_base=raw_kb))

    return bundle_from_dict({
        "manifest": raw_manifest,
        "knowledge_bases": [{
            "knowledge_base": e.knowledge_base,
            "documents": e.documents
        } for e in kb_entries],
        "tools": _load_dir_items(bundle_path / "tools"),
        "ces_apps": _load_dir_items(bundle_path / "ces_apps"),
        "workflows": _load_dir_items(bundle_path / "workflows"),
        "generators": _load_dir_items(bundle_path / "generators"),
        "companion_agents": _load_dir_items(bundle_path / "companion_agents"),
        "profiles": _load_dir_items(bundle_path / "profiles"),
    })


def load_mapping_config(map_path: Path) -> MappingConfig:
    """Loads environment mapping/override rules from a JSON file."""
    data = _read_json(map_path)
    return MappingConfig(
        resource_map=dict(data.get("resource_map", {})),
        ces_app_map=dict(data.get("ces_app_map", {})),
        string_replacements=dict(data.get("string_replacements", {})),
        secret_overrides=dict(data.get("secret_overrides", {})),
    )


def generate_mapping_template(
    bundle: ConfigBundle,
    target_project: str = "<TARGET_PROJECT_ID>",
    target_location: str = "",
) -> dict[str, Any]:
    """Builds a pre-populated ``mapping.json`` template from a bundle."""
    dst_loc = target_location or bundle.manifest.source_location or "global"
    src_proj = bundle.manifest.source_project
    src_loc = bundle.manifest.source_location

    refs = extract_external_references(bundle,
                                       target_project=target_project,
                                       target_location=dst_loc)

    resource_map: dict[str, str] = {}
    ces_app_map: dict[str, str] = {}
    for ref in refs:
        if ref.kind == "ces_app":
            ces_app_map[ref.source_name] = (ref.suggested_target or
                                            ref.source_name)
        elif ref.kind in ("ces_tool", "ces_toolset"):
            # Extract parent CES app prefix so one mapping covers all tools
            parts = ref.source_name.split("/")
            if len(parts) >= 6:
                app_name = "/".join(parts[:6])
                ces_app_map.setdefault(
                    app_name,
                    rewrite_reference_string(
                        app_name,
                        src_project=src_proj,
                        src_location=src_loc,
                        dst_project=target_project,
                        dst_location=dst_loc,
                    ),
                )
        elif ref.kind != "gcs_uri":
            resource_map[ref.source_name] = (ref.suggested_target or
                                             ref.source_name)

    secret_overrides: dict[str, dict[str, str]] = {}
    for tool in bundle.tools:
        auth = tool.get("openApiSpec", {}).get("authentication", {})
        tool_name = tool.get("name", "")
        if not tool_name or not isinstance(auth, dict):
            continue
        entries: dict[str, str] = {}
        if "apiKeyConfig" in auth:
            entries["openApiSpec.authentication.apiKeyConfig.apiKey"] = (
                "${TOOL_API_KEY}")
        if "oauthConfig" in auth:
            entries["openApiSpec.authentication.oauthConfig.clientSecret"] = (
                "${TOOL_OAUTH_CLIENT_SECRET}")
        if "bearerTokenConfig" in auth:
            entries["openApiSpec.authentication.bearerTokenConfig.token"] = (
                "${TOOL_BEARER_TOKEN}")
        if entries:
            secret_overrides[tool_name] = entries

    return {
        "_comment":
            ("Review and adjust environment-specific resource mappings. "
             "Use ${ENV_VAR} syntax for secrets instead of committing raw keys."
            ),
        "resource_map": resource_map,
        "ces_app_map": ces_app_map,
        "string_replacements": {},
        "secret_overrides": secret_overrides,
    }


def save_id_map(id_map: IdMap, output_path: Path) -> Path:
    """Writes an ``IdMap`` execution report to JSON."""
    _write_json(output_path, asdict(id_map))
    return output_path


def load_id_map(state_path: Path) -> IdMap:
    """Loads a saved ``IdMap`` state file from disk."""
    data = _read_json(state_path)
    return IdMap(
        source_project=data.get("source_project", ""),
        source_location=data.get("source_location", "global"),
        target_project=data.get("target_project", ""),
        target_location=data.get("target_location", "global"),
        resources=dict(data.get("resources", {})),
        applied=list(data.get("applied", [])),
        warnings=list(data.get("warnings", [])),
    )


def load_decisions_file(decisions_path: Path) -> dict[str, ConflictDecision]:
    """Loads per-resource conflict decisions from a JSON file."""
    raw = _read_json(decisions_path)
    if not isinstance(raw, dict):
        raise ValueError("Decisions file must contain a JSON object.")
    decisions: dict[str, ConflictDecision] = {}
    for src_name, val in raw.items():
        if src_name.startswith("_"):
            continue
        if isinstance(val, str):
            decisions[src_name] = ConflictDecision(action=val)
        elif isinstance(val, dict) and isinstance(val.get("action"), str):
            decisions[src_name] = ConflictDecision(
                action=val["action"],
                target=val.get("target"),
            )
    return decisions
