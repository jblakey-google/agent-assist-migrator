"""Core data models for Agent Assist configuration bundles and plans."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class ResourceType(str, Enum):
    """Supported Dialogflow and Companion Agent resource types."""

    KNOWLEDGE_BASE = "knowledge_bases"
    TOOL = "tools"
    COMPANION_AGENT_WORKFLOW = "workflows"
    GENERATOR = "generators"
    COMPANION_AGENT = "companion_agents"
    CONVERSATION_PROFILE = "profiles"
    CES_APP = "ces_apps"


# Topological import order so referenced dependencies exist before dependents.
IMPORT_ORDER: tuple[ResourceType, ...] = (
    ResourceType.KNOWLEDGE_BASE,
    ResourceType.TOOL,
    ResourceType.CES_APP,
    ResourceType.COMPANION_AGENT_WORKFLOW,
    ResourceType.GENERATOR,
    ResourceType.COMPANION_AGENT,
    ResourceType.CONVERSATION_PROFILE,
)

ID_PRESERVING_TYPES: frozenset[ResourceType] = frozenset({
    ResourceType.TOOL,
    ResourceType.COMPANION_AGENT_WORKFLOW,
    ResourceType.GENERATOR,
    ResourceType.COMPANION_AGENT,
})


class ConflictPolicy(str, Enum):
    """Behavior when a matching resource already exists in the target."""

    SKIP = "skip"
    UPDATE = "update"
    CREATE_NEW = "create-new"


class ActionOp(str, Enum):
    """Planned operation for a single resource during migration."""

    CREATE = "CREATE"
    UPDATE = "UPDATE"
    SKIP = "SKIP"
    WARN = "WARN"


@dataclass
class KnowledgeBaseEntry:
    """A Knowledge Base paired with its exported documents."""

    knowledge_base: dict[str, Any]
    documents: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ExternalReference:
    """An external GCP resource reference discovered inside a bundle."""

    kind: str
    source_name: str
    referenced_by: str
    suggested_target: Optional[str] = None


@dataclass
class BundleWarning:
    """Advisory warning detected during export, rewrite, or preflight."""

    severity: str  # "warning" | "error"
    resource_name: str
    code: str
    message: str


@dataclass
class BundleManifest:
    """Metadata describing an exported configuration bundle."""

    schema_version: str = "1.0"
    source_project: str = ""
    source_location: str = "global"
    exported_at: str = ""
    root_profiles: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    external_references: list[ExternalReference] = field(default_factory=list)
    warnings: list[BundleWarning] = field(default_factory=list)
    workflows_status: str = "unknown"  # "exported" | "unavailable" | "skipped"


@dataclass
class ConfigBundle:
    """In-memory representation of a portable Agent Assist config bundle."""

    manifest: BundleManifest = field(default_factory=BundleManifest)
    knowledge_bases: list[KnowledgeBaseEntry] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    workflows: list[dict[str, Any]] = field(default_factory=list)
    generators: list[dict[str, Any]] = field(default_factory=list)
    companion_agents: list[dict[str, Any]] = field(default_factory=list)
    profiles: list[dict[str, Any]] = field(default_factory=list)
    ces_apps: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MappingConfig:
    """Environment-specific mapping and override rules for import."""

    resource_map: dict[str, str] = field(default_factory=dict)
    ces_app_map: dict[str, str] = field(default_factory=dict)
    string_replacements: dict[str, str] = field(default_factory=dict)
    secret_overrides: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class ConflictDecision:
    """Explicit per-resource conflict resolution directive."""

    action: str  # overwrite | update | reuse | skip | create-new | bind
    target: Optional[str] = None


@dataclass
class PlannedAction:
    """Single planned change in a target project/location."""

    resource_type: ResourceType
    operation: ActionOp
    source_name: str
    display_name: str
    target_name: Optional[str] = None
    reason: str = ""
    changed_fields: list[str] = field(default_factory=list)
    payload: Optional[dict[str, Any]] = None
    extra: dict[str, Any] = field(default_factory=dict)
    candidates: list[str] = field(default_factory=list)


@dataclass
class MigrationPlan:
    """Full dry-run plan for migrating a bundle into a target environment."""

    source_project: str
    source_location: str
    target_project: str
    target_location: str
    conflict_policy: ConflictPolicy
    preserve_ids: bool
    actions: list[PlannedAction] = field(default_factory=list)
    warnings: list[BundleWarning] = field(default_factory=list)
    fingerprint: str = ""

    def has_errors(self) -> bool:
        """Returns True if any preflight warning has severity 'error'."""
        return any(w.severity == "error" for w in self.warnings)


@dataclass
class IdMap:
    """Tracks source-to-target resource name mappings across an import."""

    source_project: str
    source_location: str
    target_project: str
    target_location: str
    resources: dict[str, str] = field(default_factory=dict)
    applied: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
