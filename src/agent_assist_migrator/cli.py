"""Command-line interface for ``aa-migrate``."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable, Optional

from agent_assist_migrator.auth import AuthError
from agent_assist_migrator.bundle import (
    generate_mapping_template,
    load_bundle,
    load_mapping_config,
    save_bundle,
    save_id_map,
)
from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.crawler import export_bundle
from agent_assist_migrator.importer import import_bundle
from agent_assist_migrator.models import (
    ActionOp,
    ConfigBundle,
    ConflictPolicy,
    MappingConfig,
    MigrationPlan,
    ResourceType,
)
from agent_assist_migrator.planner import build_migration_plan
from agent_assist_migrator.rewriter import get_display_name

ClientBuilder = Callable[..., DialogflowRestClient]


def _default_client_builder(
    project_id: str,
    location: str,
    auth_mode: str = "auto",
    quota_project: Optional[str] = None,
) -> DialogflowRestClient:
    """Default factory creating a live ``DialogflowRestClient``."""
    return DialogflowRestClient(
        project_id=project_id,
        location=location,
        auth_mode=auth_mode,  # type: ignore[arg-type]
        quota_project=quota_project,
    )


def _print_plan(plan: MigrationPlan, as_json: bool = False) -> None:
    """Prints a ``MigrationPlan`` in human-readable or JSON format."""
    if as_json:
        payload = {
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
            "warnings": [asdict(w) for w in plan.warnings],
            "actions": [{
                "resource_type": a.resource_type.value,
                "operation": a.operation.value,
                "source_name": a.source_name,
                "target_name": a.target_name,
                "display_name": a.display_name,
                "reason": a.reason,
                "changed_fields": a.changed_fields,
                "extra": a.extra,
            } for a in plan.actions],
        }
        print(json.dumps(payload, indent=2))
        return

    print(f"Migration Plan: {plan.source_project}/{plan.source_location} -> "
          f"{plan.target_project}/{plan.target_location}")
    print(f"Policy: on-conflict={plan.conflict_policy.value}, "
          f"preserve-ids={plan.preserve_ids}")
    print("")
    if not plan.actions:
        print("No resources in bundle.")
    for act in plan.actions:
        doc_count = act.extra.get("document_count")
        extra_str = f" (+{doc_count} doc(s))" if doc_count else ""
        target_part = f" -> {act.target_name}" if act.target_name else ""
        print(f"  [{act.operation.value:<6}] {act.resource_type.value:<20} "
              f"{act.display_name!r}{target_part}{extra_str} ({act.reason})")
        if act.changed_fields:
            preview = ", ".join(act.changed_fields[:8])
            more = (f" (+{len(act.changed_fields) - 8} more)"
                    if len(act.changed_fields) > 8 else "")
            print(f"           changed: {preview}{more}")

    if plan.warnings:
        print("\nPreflight Warnings:")
        for w in plan.warnings:
            print(f"  - [{w.severity.upper()}] {w.code} "
                  f"({w.resource_name}): {w.message}")


def _confirm_apply(plan: MigrationPlan) -> bool:
    """Prompts for interactive confirmation before mutating target project."""
    mutating = sum(1 for a in plan.actions
                   if a.operation in (ActionOp.CREATE, ActionOp.UPDATE))
    if mutating == 0:
        return True
    try:
        answer = input(f"\nApply {mutating} change(s) to {plan.target_project}/"
                       f"{plan.target_location}? [y/N]: ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _load_optional_mapping(map_file: Optional[str]) -> MappingConfig:
    """Loads ``MappingConfig`` if ``map_file`` is given."""
    if not map_file:
        return MappingConfig()
    return load_mapping_config(Path(map_file))


def _cmd_list(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate list``."""
    client = build_client(args.project, args.location, args.auth_mode,
                          args.quota_project)
    selected = args.type
    result: dict[str, Any] = {}

    if selected in ("all", "profiles"):
        result["profiles"] = client.list_conversation_profiles()
    if selected in ("all", "companion_agents"):
        result["companion_agents"] = client.list_companion_agents()
    if selected in ("all", "workflows"):
        try:
            result["workflows"] = client.list_workflows()
        except ApiError as err:
            if err.is_unimplemented():
                result["workflows_unavailable"] = True
            else:
                raise
    if selected in ("all", "generators"):
        result["generators"] = client.list_generators()
    if selected in ("all", "tools"):
        result["tools"] = client.list_tools()
    if selected in ("all", "knowledge_bases"):
        result["knowledge_bases"] = client.list_knowledge_bases()

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    for section, items in result.items():
        if section == "workflows_unavailable":
            print(
                "\nworkflows: (endpoint unavailable / project not allowlisted)")
            continue
        print(f"\n{section} ({len(items)}):")
        for item in items:
            item_name = item.get("name", "")
            print(f"  - {get_display_name(item)}  [{item_name}]")
    return 0


def _cmd_export(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate export``."""
    client = build_client(args.project, args.location, args.auth_mode,
                          args.quota_project)
    only_types = ({ResourceType(t) for t in args.only} if args.only else None)
    bundle = export_bundle(
        client,
        profiles=args.profile,
        export_all=args.all,
        include_workflows=args.include_workflows,
        include_ces_apps=args.include_ces_apps,
        only_types=only_types,
    )
    dest = save_bundle(bundle, Path(args.out))
    print(f"Exported bundle to {dest}")
    for k, v in bundle.manifest.counts.items():
        print(f"  {k}: {v}")
    if bundle.manifest.warnings:
        print(f"Warnings: {len(bundle.manifest.warnings)} (see manifest.json)")
    return 0


def _cmd_init_map(args: argparse.Namespace) -> int:
    """Handles ``aa-migrate init-map``."""
    bundle = load_bundle(Path(args.bundle))
    template = generate_mapping_template(
        bundle,
        target_project=args.target_project,
        target_location=args.target_location or bundle.manifest.source_location,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(template, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote mapping template to {out_path}")
    return 0


def _cmd_plan(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate plan``."""
    bundle = load_bundle(Path(args.bundle))
    target_location = args.target_location or bundle.manifest.source_location
    target_client = build_client(args.target_project, target_location,
                                 args.auth_mode, args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    plan = build_migration_plan(
        bundle,
        target_client,
        conflict_policy=ConflictPolicy(args.on_conflict),
        preserve_ids=not args.no_preserve_ids,
        strip_unsupported_features=args.strip_unsupported_features,
        mapping=mapping,
    )
    _print_plan(plan, as_json=args.json)
    return 1 if plan.has_errors() else 0


def _execute_plan_and_import(
    bundle: ConfigBundle,
    target_client: DialogflowRestClient,
    conflict_policy: ConflictPolicy,
    preserve_ids: bool,
    publish_workflows: bool,
    strip_unsupported_features: bool,
    mapping: MappingConfig,
    dry_run: bool,
    assume_yes: bool,
    state_out: Optional[str],
    as_json: bool,
) -> int:
    """Shared execution path for ``import`` and ``migrate``."""
    plan = build_migration_plan(
        bundle,
        target_client,
        conflict_policy=conflict_policy,
        preserve_ids=preserve_ids,
        strip_unsupported_features=strip_unsupported_features,
        mapping=mapping,
    )

    if dry_run:
        _print_plan(plan, as_json=as_json)
        return 1 if plan.has_errors() else 0

    if not as_json:
        _print_plan(plan, as_json=False)

    if not assume_yes and not _confirm_apply(plan):
        print("Aborted.", file=sys.stderr)
        return 1

    id_map = import_bundle(
        bundle,
        target_client,
        conflict_policy=conflict_policy,
        preserve_ids=preserve_ids,
        publish_workflows=publish_workflows,
        strip_unsupported_features=strip_unsupported_features,
        mapping=mapping,
    )
    if state_out:
        save_id_map(id_map, Path(state_out))

    if as_json:
        print(json.dumps(asdict(id_map), indent=2))
    else:
        print("\nImport complete:")
        for entry in id_map.applied:
            op = entry["operation"]
            rtype = entry["type"]
            dname = entry["display_name"]
            tgt = entry["target"]
            print(f"  [{op:<6}] {rtype:<20} {dname!r} -> {tgt}")
        if state_out:
            print(f"\nSaved ID map to {state_out}")
        for w in id_map.warnings:
            w_code = w["code"]
            w_msg = w["message"]
            print(f"  [WARNING] {w_code}: {w_msg}")
    return 0


def _cmd_import(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate import``."""
    bundle = load_bundle(Path(args.bundle))
    target_location = args.target_location or bundle.manifest.source_location
    target_client = build_client(args.target_project, target_location,
                                 args.auth_mode, args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    return _execute_plan_and_import(
        bundle=bundle,
        target_client=target_client,
        conflict_policy=ConflictPolicy(args.on_conflict),
        preserve_ids=not args.no_preserve_ids,
        publish_workflows=args.publish_workflows,
        strip_unsupported_features=args.strip_unsupported_features,
        mapping=mapping,
        dry_run=args.dry_run,
        assume_yes=args.yes,
        state_out=args.state_out,
        as_json=args.json,
    )


def _cmd_migrate(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate migrate``."""
    src_client = build_client(
        args.source_project,
        args.source_location,
        args.auth_mode,
        args.quota_project,
    )
    bundle = export_bundle(
        src_client,
        profiles=args.profile,
        export_all=args.all,
        include_workflows=args.include_workflows,
        include_ces_apps=args.include_ces_apps,
    )
    if args.save_bundle:
        save_bundle(bundle, Path(args.save_bundle))
    else:
        # Touch a temp dir only if needed? Not needed, bundle stays in memory.
        _ = tempfile.gettempdir()

    target_location = args.target_location or args.source_location
    target_client = build_client(args.target_project, target_location,
                                 args.auth_mode, args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    return _execute_plan_and_import(
        bundle=bundle,
        target_client=target_client,
        conflict_policy=ConflictPolicy(args.on_conflict),
        preserve_ids=not args.no_preserve_ids,
        publish_workflows=args.publish_workflows,
        strip_unsupported_features=args.strip_unsupported_features,
        mapping=mapping,
        dry_run=args.dry_run,
        assume_yes=args.yes,
        state_out=args.state_out,
        as_json=args.json,
    )


def _cmd_diff(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate diff``."""
    if args.bundle:
        bundle = load_bundle(Path(args.bundle))
    else:
        if not args.source_project:
            raise ValueError("Provide --bundle or --source-project.")
        src_client = build_client(
            args.source_project,
            args.source_location,
            args.auth_mode,
            args.quota_project,
        )
        bundle = export_bundle(
            src_client,
            profiles=args.profile,
            export_all=not bool(args.profile),
        )

    target_location = args.target_location or bundle.manifest.source_location
    target_client = build_client(args.target_project, target_location,
                                 args.auth_mode, args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    plan = build_migration_plan(
        bundle,
        target_client,
        conflict_policy=ConflictPolicy.UPDATE,
        preserve_ids=True,
        mapping=mapping,
    )
    _print_plan(plan, as_json=args.json)
    has_drift = any(
        a.operation in (ActionOp.CREATE, ActionOp.UPDATE) for a in plan.actions)
    return 2 if has_drift else 0


def build_parser() -> argparse.ArgumentParser:
    """Constructs the top-level ``aa-migrate`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="aa-migrate",
        description=(
            "Migrate Dialogflow Conversation Profiles, Companion Agents, "
            "Workflows, Generators, Tools, and Knowledge Bases across GCP "
            "projects."),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_auth_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--auth-mode",
            choices=["auto", "adc", "user", "env"],
            default="auto",
            help="Token resolution strategy (default: auto)",
        )
        p.add_argument(
            "--quota-project",
            default=None,
            help="Optional x-goog-user-project override",
        )

    # list
    p_list = sub.add_parser("list", help="List resources in a GCP project")
    p_list.add_argument("--project", required=True)
    p_list.add_argument("--location", default="global")
    p_list.add_argument(
        "--type",
        choices=[
            "all",
            "profiles",
            "companion_agents",
            "workflows",
            "generators",
            "tools",
            "knowledge_bases",
        ],
        default="all",
    )
    p_list.add_argument("--json", action="store_true")
    _add_auth_args(p_list)

    # export
    p_exp = sub.add_parser(
        "export", help="Export profiles and dependencies to a portable bundle")
    p_exp.add_argument("--project", required=True)
    p_exp.add_argument("--location", default="global")
    p_exp.add_argument(
        "--profile",
        action="append",
        help=
        "ConversationProfile ID, resource name, or displayName (repeatable)",
    )
    p_exp.add_argument(
        "--all",
        action="store_true",
        help="Export all supported resources in project/location",
    )
    p_exp.add_argument(
        "--out",
        default="./aa-bundle",
        help="Output bundle directory or .json file (default: ./aa-bundle)",
    )
    wf_group = p_exp.add_mutually_exclusive_group()
    wf_group.add_argument(
        "--include-workflows",
        dest="include_workflows",
        action="store_const",
        const=True,
        default=None,
        help="Require companionAgentWorkflows export",
    )
    wf_group.add_argument(
        "--no-workflows",
        dest="include_workflows",
        action="store_const",
        const=False,
        help="Skip companionAgentWorkflows export",
    )
    p_exp.add_argument(
        "--include-ces-apps",
        action="store_true",
        help="Also export referenced CES apps via ces.googleapis.com",
    )
    p_exp.add_argument(
        "--only",
        action="append",
        choices=[r.value for r in ResourceType],
        help="Export only selected resource type(s)",
    )
    _add_auth_args(p_exp)

    # init-map
    p_map = sub.add_parser(
        "init-map",
        help="Generate a mapping.json template from an exported bundle",
    )
    p_map.add_argument("--bundle", required=True)
    p_map.add_argument("--target-project", required=True)
    p_map.add_argument("--target-location", default=None)
    p_map.add_argument("--out", default="mapping.json")

    def _add_target_apply_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--target-project", required=True)
        p.add_argument("--target-location", default=None)
        p.add_argument("--map-file", default=None)
        p.add_argument(
            "--on-conflict",
            choices=[c.value for c in ConflictPolicy],
            default=ConflictPolicy.UPDATE.value,
        )
        p.add_argument(
            "--no-preserve-ids",
            action="store_true",
            help=("Let target project assign fresh IDs for "
                  "Tools/Generators/CompanionAgents"),
        )
        p.add_argument(
            "--strip-unsupported-features",
            action="store_true",
            help=("Omit non-portable SuggestionFeature types (such as "
                  "SPELL_GRAMMAR_CORRECTION) rejected by v2beta1 create/patch"),
        )
        p.add_argument("--json", action="store_true")
        _add_auth_args(p)

    # plan
    p_plan = sub.add_parser(
        "plan", help="Dry-run migration plan against a target project")
    p_plan.add_argument("--bundle", required=True)
    _add_target_apply_args(p_plan)

    # import
    p_imp = sub.add_parser(
        "import", help="Import an exported bundle into a target project")
    p_imp.add_argument("--bundle", required=True)
    _add_target_apply_args(p_imp)
    p_imp.add_argument("--publish-workflows", action="store_true")
    p_imp.add_argument("--dry-run", action="store_true")
    p_imp.add_argument("--yes", "-y", action="store_true")
    p_imp.add_argument("--state-out", default=None)

    # migrate
    p_mig = sub.add_parser(
        "migrate",
        help="Export from source and import directly into target project",
    )
    p_mig.add_argument("--source-project", required=True)
    p_mig.add_argument("--source-location", default="global")
    p_mig.add_argument("--profile", action="append")
    p_mig.add_argument("--all", action="store_true")
    mig_wf = p_mig.add_mutually_exclusive_group()
    mig_wf.add_argument(
        "--include-workflows",
        dest="include_workflows",
        action="store_const",
        const=True,
        default=None,
    )
    mig_wf.add_argument(
        "--no-workflows",
        dest="include_workflows",
        action="store_const",
        const=False,
    )
    p_mig.add_argument("--include-ces-apps", action="store_true")
    p_mig.add_argument("--save-bundle", default=None)
    _add_target_apply_args(p_mig)
    p_mig.add_argument("--publish-workflows", action="store_true")
    p_mig.add_argument("--dry-run", action="store_true")
    p_mig.add_argument("--yes", "-y", action="store_true")
    p_mig.add_argument("--state-out", default=None)

    # diff
    p_diff = sub.add_parser(
        "diff",
        help="Compare a bundle or source project against a target project",
    )
    p_diff.add_argument("--bundle", default=None)
    p_diff.add_argument("--source-project", default=None)
    p_diff.add_argument("--source-location", default="global")
    p_diff.add_argument("--profile", action="append")
    p_diff.add_argument("--target-project", required=True)
    p_diff.add_argument("--target-location", default=None)
    p_diff.add_argument("--map-file", default=None)
    p_diff.add_argument("--json", action="store_true")
    _add_auth_args(p_diff)

    return parser


def main(
    argv: Optional[list[str]] = None,
    client_builder: ClientBuilder = _default_client_builder,
) -> int:
    """CLI entry point for ``aa-migrate``."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            return _cmd_list(args, client_builder)
        if args.command == "export":
            return _cmd_export(args, client_builder)
        if args.command == "init-map":
            return _cmd_init_map(args)
        if args.command == "plan":
            return _cmd_plan(args, client_builder)
        if args.command == "import":
            return _cmd_import(args, client_builder)
        if args.command == "migrate":
            return _cmd_migrate(args, client_builder)
        if args.command == "diff":
            return _cmd_diff(args, client_builder)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except (AuthError, ApiError, FileNotFoundError, ValueError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
