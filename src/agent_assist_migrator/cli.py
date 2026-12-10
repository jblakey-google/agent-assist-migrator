"""Command-line interface for ``agent-assist-migrator``."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable, Optional

from agent_assist_migrator.ai_coach_migrator import migrate_ai_coach_bundle
from agent_assist_migrator.auth import AuthError
from agent_assist_migrator.bpmn_converter import (
    convert_bpmn_batch,
    generate_tool_map_template,
    verify_bpmn_conversion,
)
from agent_assist_migrator.bundle import (
    generate_mapping_template,
    load_bundle,
    load_decisions_file,
    load_id_map,
    load_mapping_config,
    save_bundle,
)
from agent_assist_migrator.client import ApiError, DialogflowRestClient
from agent_assist_migrator.crawler import export_bundle
from agent_assist_migrator.importer import (
    import_bundle,
    rollback_from_id_map,
)
from agent_assist_migrator.models import (
    ActionOp,
    ConfigBundle,
    ConflictDecision,
    ConflictPolicy,
    MappingConfig,
    MigrationPlan,
    ResourceType,
)
from agent_assist_migrator.planner import build_migration_plan
from agent_assist_migrator.rewriter import (
    extract_nested_workflow_refs,
    get_display_name,
)
from agent_assist_migrator.skill_installer import (
    install_skill,
    resolve_target_roots,
)
from agent_assist_migrator.workflow_validator import (
    validate_workflow_batch,
    WorkflowValidationReport,
)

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


def _plan_to_dict(plan: MigrationPlan) -> dict[str, Any]:
    """Serializes a ``MigrationPlan`` to a JSON-compatible dict."""
    return {
        "plan_fingerprint":
            plan.fingerprint,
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
            "candidates": a.candidates,
            "extra": a.extra,
        } for a in plan.actions],
    }


def _print_plan(plan: MigrationPlan, as_json: bool = False) -> None:
    """Prints a ``MigrationPlan`` in human-readable or JSON format."""
    if as_json:
        print(json.dumps(_plan_to_dict(plan), indent=2))
        return

    print(f"Migration Plan: {plan.source_project}/{plan.source_location} -> "
          f"{plan.target_project}/{plan.target_location}")
    print(f"Policy: on-conflict={plan.conflict_policy.value}, "
          f"preserve-ids={plan.preserve_ids}")
    if plan.fingerprint:
        print(f"Fingerprint: {plan.fingerprint[:16]}")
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
        workflows=args.workflow,
        companion_agents=args.companion_agent,
        generators=args.generator,
        tools=args.tool,
        workflow_version=args.workflow_version,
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


def _load_optional_decisions(
    decisions_file: Optional[str],) -> dict[str, ConflictDecision]:
    """Loads ``ConflictDecision`` map if ``decisions_file`` is given."""
    if not decisions_file:
        return {}
    return load_decisions_file(Path(decisions_file))


def _prompt_interactive_decisions(
    plan: MigrationPlan,
    existing_decisions: dict[str, ConflictDecision],
) -> dict[str, ConflictDecision]:
    """Interactively asks how to handle each conflict or ambiguous match."""
    decisions = dict(existing_decisions)
    for act in plan.actions:
        if act.source_name in decisions:
            continue
        is_ambig = bool(act.candidates)
        if not is_ambig and act.operation != ActionOp.UPDATE:
            continue
        print(f"\nConflict for {act.resource_type.value} {act.display_name!r}:")
        if is_ambig:
            for idx, cand in enumerate(act.candidates, start=1):
                print(f"  {idx}. {cand}")
        else:
            print(f"  Target: {act.target_name} ({act.reason})")
        extra_opt = " / target #" if is_ambig else ""
        choice = input("Choose [o]verwrite / [r]euse(skip) / [c]reate-new"
                       f"{extra_opt}: ").strip().lower()
        if is_ambig and choice.isdigit():
            c_idx = int(choice) - 1
            if 0 <= c_idx < len(act.candidates):
                decisions[act.source_name] = ConflictDecision(
                    action="bind", target=act.candidates[c_idx])
        elif choice in ("r", "reuse", "s", "skip"):
            decisions[act.source_name] = ConflictDecision(action="reuse")
        elif choice in ("c", "create", "create-new"):
            decisions[act.source_name] = ConflictDecision(action="create-new")
        elif choice in ("o", "overwrite", "u", "update"):
            decisions[act.source_name] = ConflictDecision(action="overwrite")
    return decisions


def _cmd_plan(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate plan``."""
    bundle = load_bundle(Path(args.bundle))
    target_location = args.target_location or bundle.manifest.source_location
    target_client = build_client(args.target_project, target_location,
                                 args.auth_mode, args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    decisions = _load_optional_decisions(args.decisions_file)
    plan = build_migration_plan(
        bundle,
        target_client,
        conflict_policy=ConflictPolicy(args.on_conflict),
        preserve_ids=not args.no_preserve_ids,
        strip_unsupported_features=args.strip_unsupported_features,
        mapping=mapping,
        strict_refs=args.strict_refs,
        allow_unresolved_refs=args.allow_unresolved_refs,
        preserve_target_fields=args.preserve_target_fields,
        add_missing_tools=args.add_missing_tools,
        decisions=decisions,
        ignore_conflicts=args.ignore_conflicts,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(_plan_to_dict(plan), indent=2) + "\n",
                            encoding="utf-8")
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
    strict_refs: bool = False,
    allow_unresolved_refs: bool = False,
    preserve_target_fields: Optional[list[str]] = None,
    add_missing_tools: bool = False,
    plan_file: Optional[str] = None,
    decisions: Optional[dict[str, ConflictDecision]] = None,
    ignore_conflicts: bool = False,
    interactive: bool = False,
) -> int:
    """Shared execution path for ``import`` and ``migrate``."""
    decisions = dict(decisions or {})
    plan = build_migration_plan(
        bundle,
        target_client,
        conflict_policy=conflict_policy,
        preserve_ids=preserve_ids,
        strip_unsupported_features=strip_unsupported_features,
        mapping=mapping,
        strict_refs=strict_refs,
        allow_unresolved_refs=allow_unresolved_refs,
        preserve_target_fields=preserve_target_fields,
        add_missing_tools=add_missing_tools,
        decisions=decisions,
        ignore_conflicts=ignore_conflicts,
    )

    if interactive and not dry_run and not as_json:
        decisions = _prompt_interactive_decisions(plan, decisions)
        plan = build_migration_plan(
            bundle,
            target_client,
            conflict_policy=conflict_policy,
            preserve_ids=preserve_ids,
            strip_unsupported_features=strip_unsupported_features,
            mapping=mapping,
            strict_refs=strict_refs,
            allow_unresolved_refs=allow_unresolved_refs,
            preserve_target_fields=preserve_target_fields,
            add_missing_tools=add_missing_tools,
            decisions=decisions,
            ignore_conflicts=ignore_conflicts,
        )

    if plan_file:
        saved = json.loads(Path(plan_file).read_text(encoding="utf-8"))
        expected_fp = saved.get("plan_fingerprint", "")
        if not expected_fp or expected_fp != plan.fingerprint:
            raise ValueError("Target drift detected: current plan fingerprint "
                             f"{plan.fingerprint!r} does not match saved plan "
                             f"{expected_fp!r} from '{plan_file}'. "
                             "Re-run 'agent-assist-migrator plan'.")

    if dry_run or plan.has_errors():
        _print_plan(plan, as_json=as_json)
        return 1 if plan.has_errors() else 0

    if not as_json:
        _print_plan(plan, as_json=False)

    if not assume_yes and not ignore_conflicts and not _confirm_apply(plan):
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
        allow_unresolved_refs=allow_unresolved_refs,
        preserve_target_fields=preserve_target_fields,
        add_missing_tools=add_missing_tools,
        decisions=decisions,
        ignore_conflicts=ignore_conflicts,
        state_out=Path(state_out) if state_out else None,
    )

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


def _check_readonly_target(
    project_id: str,
    *resource_names: str,
) -> None:
    """Blocks mutating writes to targets in ``AA_MIGRATE_READONLY``."""
    raw = os.environ.get("AA_MIGRATE_READONLY", "").strip()
    if not raw:
        return
    protected = {item.strip() for item in raw.split(",") if item.strip()}
    candidates = [project_id, *resource_names]
    for cand in candidates:
        if not cand:
            continue
        if cand in protected:
            raise PermissionError(
                f"Target {cand!r} is protected by AA_MIGRATE_READONLY; "
                "refusing to mutate.")


def _cmd_import(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate import``."""
    if not args.dry_run:
        _check_readonly_target(args.target_project)
    bundle = load_bundle(Path(args.bundle))
    target_location = args.target_location or bundle.manifest.source_location
    target_client = build_client(args.target_project, target_location,
                                 args.auth_mode, args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    decisions = _load_optional_decisions(args.decisions_file)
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
        strict_refs=args.strict_refs,
        allow_unresolved_refs=args.allow_unresolved_refs,
        preserve_target_fields=args.preserve_target_fields,
        add_missing_tools=args.add_missing_tools,
        plan_file=args.plan_file,
        decisions=decisions,
        ignore_conflicts=args.ignore_conflicts,
        interactive=args.interactive,
    )


def _cmd_migrate(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate migrate``."""
    if not args.dry_run:
        _check_readonly_target(args.target_project)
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
        workflows=args.workflow,
        companion_agents=args.companion_agent,
        generators=args.generator,
        tools=args.tool,
        workflow_version=args.workflow_version,
    )
    if args.save_bundle:
        save_bundle(bundle, Path(args.save_bundle))
    else:
        _ = tempfile.gettempdir()

    target_location = args.target_location or args.source_location
    target_client = build_client(args.target_project, target_location,
                                 args.auth_mode, args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    decisions = _load_optional_decisions(args.decisions_file)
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
        strict_refs=args.strict_refs,
        allow_unresolved_refs=args.allow_unresolved_refs,
        preserve_target_fields=args.preserve_target_fields,
        add_missing_tools=args.add_missing_tools,
        decisions=decisions,
        ignore_conflicts=args.ignore_conflicts,
        interactive=args.interactive,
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
            workflow_version=args.workflow_version,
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
        preserve_target_fields=args.preserve_target_fields,
    )
    _print_plan(plan, as_json=args.json)
    has_drift = any(
        a.operation in (ActionOp.CREATE, ActionOp.UPDATE) for a in plan.actions)
    return 2 if has_drift else 0


def _load_workflow_files(
    raw_paths: list[str],) -> tuple[list[dict[str, Any]], list[str]]:
    """Loads CompanionAgentWorkflow JSON dicts from file/directory paths."""
    workflows: list[dict[str, Any]] = []
    labels: list[str] = []
    ignored_names = {
        "manifest.json",
        "mapping.json",
        "id_map.json",
        "conversion_report.json",
    }

    def _consume_file(path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            for idx, item in enumerate(data):
                if isinstance(item, dict):
                    workflows.append(item)
                    labels.append(f"{path}[{idx}]")
        elif isinstance(data, dict):
            if "workflows" in data and isinstance(data["workflows"], list):
                for idx, item in enumerate(data["workflows"]):
                    if isinstance(item, dict):
                        workflows.append(item)
                        labels.append(f"{path}#workflows[{idx}]")
            else:
                workflows.append(data)
                labels.append(str(path))
        else:
            raise ValueError(f"Workflow file {path} does not contain a JSON "
                             "object or list.")

    for raw in raw_paths:
        p = Path(raw)
        if not p.exists():
            raise FileNotFoundError(f"Workflow path not found: {raw}")
        if p.is_dir():
            files = sorted(
                f for f in p.glob("*.json") if f.name not in ignored_names)
            for f in files:
                _consume_file(f)
        else:
            _consume_file(p)
    return workflows, labels


def _print_validation_report(
    report: WorkflowValidationReport,
    workflow_count: int,
    as_json: bool = False,
) -> None:
    """Prints workflow validation issues in text or JSON format."""
    if as_json:
        print(
            json.dumps(
                {
                    "workflow_count": workflow_count,
                    "valid": report.is_valid,
                    "error_count": len(report.errors),
                    "warning_count": len(report.warnings),
                    "issues": [asdict(i) for i in report.issues],
                },
                indent=2,
            ))
        return

    print(f"Validated {workflow_count} workflow(s): "
          f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    for issue in report.issues:
        step_part = f" step={issue.step_id}" if issue.step_id else ""
        print(f"  [{issue.severity.upper():<7}] {issue.code} "
              f"({issue.workflow_name}{step_part}): {issue.message}")


def _cmd_workflow_validate(args: argparse.Namespace) -> int:
    """Handles ``aa-migrate workflow validate``."""
    workflows, labels = _load_workflow_files(args.paths)
    if not workflows:
        raise ValueError("No workflow JSON files found in given path(s).")
    report = validate_workflow_batch(workflows, labels=labels)
    _print_validation_report(report, len(workflows), as_json=args.json)
    if report.errors or (args.strict and report.warnings):
        return 1
    return 0


def _cmd_workflow_import_batch(
    args: argparse.Namespace,
    build_client: ClientBuilder,
) -> int:
    """Handles ``aa-migrate workflow import-batch``."""
    workflows, labels = _load_workflow_files(args.paths)
    if not workflows:
        raise ValueError("No workflow JSON files found in given path(s).")
    report = validate_workflow_batch(workflows, labels=labels)
    if not report.is_valid:
        _print_validation_report(report, len(workflows), as_json=args.json)
        return 1

    src_project = args.source_project or ""
    src_location = args.location
    if not src_project:
        for wf in workflows:
            name = wf.get("name", "")
            parts = name.split("/") if isinstance(name, str) else []
            if len(parts
                  ) >= 4 and parts[0] == "projects" and parts[2] == "locations":
                src_project = parts[1]
                src_location = parts[3]
                break
    src_project = src_project or args.project

    bundle = ConfigBundle(workflows=workflows)
    bundle.manifest.source_project = src_project
    bundle.manifest.source_location = src_location

    target_client = build_client(args.project, args.location, args.auth_mode,
                                 args.quota_project)
    mapping = _load_optional_mapping(args.map_file)
    plan = build_migration_plan(
        bundle,
        target_client,
        conflict_policy=ConflictPolicy(args.on_conflict),
        preserve_ids=not args.no_preserve_ids,
        mapping=mapping,
        strict_refs=args.strict_refs,
        allow_unresolved_refs=args.allow_unresolved_refs,
    )
    if args.dry_run or plan.has_errors():
        _print_plan(plan, as_json=args.json)
        return 1 if plan.has_errors() else 0

    _check_readonly_target(args.project, args.companion_agent or "")
    if not args.json:
        _print_plan(plan, as_json=False)
    if not args.yes and not _confirm_apply(plan):
        print("Aborted.", file=sys.stderr)
        return 1

    id_map = import_bundle(
        bundle,
        target_client,
        conflict_policy=ConflictPolicy(args.on_conflict),
        preserve_ids=not args.no_preserve_ids,
        publish_workflows=args.publish,
        mapping=mapping,
        allow_unresolved_refs=args.allow_unresolved_refs,
    )

    if args.companion_agent:
        # Nested child workflows do not need independent attachment to the
        # CompanionAgent (avoids consuming the 20-workflow cap and prevents
        # independent suggestion), unless --attach-nested-children is passed.
        nested_child_targets: set[str] = set()
        if not getattr(args, "attach_nested_children", False):
            for wf_obj in bundle.workflows:
                for child_ref in extract_nested_workflow_refs(wf_obj):
                    mapped_child = id_map.resources.get(child_ref, child_ref)
                    nested_child_targets.add(mapped_child)
        ca = target_client.get_companion_agent(args.companion_agent)
        specs = list(ca.get("companionAgentWorkflowSpecs") or [])
        existing_refs = {
            s.get("workflow")
            for s in specs
            if isinstance(s, dict) and s.get("workflow")
        }
        for entry in id_map.applied:
            tgt = entry.get("target", "")
            if (entry.get("type") == ResourceType.COMPANION_AGENT_WORKFLOW.value
                    and tgt and tgt not in existing_refs and
                    tgt not in nested_child_targets):
                specs.append({
                    "workflow": tgt,
                    "proactiveEnabled": True,
                    "reactiveEnabled": False,
                })
                existing_refs.add(tgt)
        patch_body: dict[str, Any] = {"companionAgentWorkflowSpecs": specs}
        if ca.get("skillConfigs"):
            patch_body["skillConfigs"] = ca["skillConfigs"]
        target_client.patch_companion_agent(
            ca.get("name", args.companion_agent),
            patch_body,
            update_mask=["companionAgentWorkflowSpecs"],
        )

    if args.json:
        print(json.dumps(asdict(id_map), indent=2))
    else:
        print("\nWorkflow batch import complete:")
        for entry in id_map.applied:
            op = entry["operation"]
            dname = entry["display_name"]
            tgt = entry["target"]
            print(f"  [{op:<6}] {dname!r} -> {tgt}")
    return 0


def _cmd_rollback(args: argparse.Namespace, build_client: ClientBuilder) -> int:
    """Handles ``aa-migrate rollback``."""
    id_map = load_id_map(Path(args.state))
    project = args.target_project or id_map.target_project
    location = args.location or id_map.target_location or "global"
    if not project:
        raise ValueError("Provide --target-project or use a state file with "
                         "target_project.")
    _check_readonly_target(project)
    to_delete = [
        e["target"]
        for e in id_map.applied
        if e.get("operation") == "CREATE" and e.get("target")
    ]
    to_restore = ([
        e["target"]
        for e in id_map.applied
        if e.get("operation") == "UPDATE" and e.get("target") and
        isinstance(e.get("previous_payload"), dict)
    ] if args.restore_updates else [])
    if not to_delete and not to_restore:
        print("Nothing to roll back (no matching CREATE/UPDATE resources "
              "in state file).")
        return 0
    if not args.yes:
        if to_delete:
            print(f"Will delete {len(to_delete)} CREATEd resource(s) in "
                  f"{project}:")
            for target in reversed(to_delete):
                print(f"  - [DELETE] {target}")
        if to_restore:
            print(f"Will restore {len(to_restore)} UPDATEd resource(s) in "
                  f"{project}:")
            for target in reversed(to_restore):
                print(f"  - [RESTORE] {target}")
        try:
            ans = input("Proceed with rollback? [y/N]: ")
        except EOFError:
            return 1
        if ans.strip().lower() not in ("y", "yes"):
            print("Aborted.", file=sys.stderr)
            return 1

    client = build_client(project, location, args.auth_mode, args.quota_project)
    rolled_back = rollback_from_id_map(
        id_map,
        client,
        restore_updates=args.restore_updates,
    )
    delete_set = set(to_delete)
    restore_set = set(to_restore)
    deleted = [t for t in rolled_back if t in delete_set]
    restored = [t for t in rolled_back if t in restore_set]
    if args.json:
        print(json.dumps({
            "deleted": deleted,
            "restored": restored,
        }, indent=2))
    else:
        print(f"Rolled back {len(rolled_back)} resource(s):")
        for target in deleted:
            print(f"  [DELETE] {target}")
        for target in restored:
            print(f"  [RESTORE] {target}")
    return 0


def _cmd_install_skill(args: argparse.Namespace) -> int:
    """Handles ``aa-migrate install-skill``."""
    roots = resolve_target_roots(
        jetski=args.jetski,
        claude=args.claude,
        codex=args.codex,
        targets=args.target,
        install_all=args.all,
    )
    results = install_skill(
        roots,
        symlink=args.symlink,
        uninstall=args.uninstall,
    )
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for item in results:
            action = item["action"]
            path = item["path"]
            if action == "symlinked":
                src = item["source"]
                print(f"Symlinked {path} -> {src}")
            elif action == "installed":
                print(f"Installed {path}")
            elif action == "removed":
                print(f"Removed {path}")
            else:
                print(f"Not installed: {path}")
    return 0


def _cmd_migrate_ai_coach(args: argparse.Namespace) -> int:
    """Handles ``aa-migrate migrate-ai-coach``."""
    summary = migrate_ai_coach_bundle(
        input_path=args.input,
        output_dir=Path(args.out),
        project_id=args.project,
        location=args.location,
        ces_app=args.ces_app,
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        n_agents = summary["converted_agents"]
        n_warns = summary["total_warnings"]
        print(f"Converted {n_agents} AI Coach generator(s) "
              f"-> {args.out} (warnings={n_warns})")
    return 0


def _cmd_convert_bpmn(args: argparse.Namespace) -> int:
    """Handles ``aa-migrate convert-bpmn``."""
    input_paths = [Path(p) for p in args.inputs]
    if args.verify:
        result = verify_bpmn_conversion(input_paths, Path(args.verify))
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            status = "PASSED" if result["passed"] else "FAILED"
            n_wfs = result["workflow_count"]
            n_errs = len(result["validation_errors"])
            n_warns = len(result["validation_warnings"])
            n_unres = len(result["unresolved_sentinels"])
            n_urls = len(result["missing_urls"])
            print(f"BPMN verification {status} ({n_wfs} "
                  f"workflow(s)) -> {args.verify}")
            print(f"  errors={n_errs}, warnings={n_warns}, "
                  f"unresolved={n_unres}, missing_urls={n_urls}")
        return 0 if result["passed"] else 1

    if args.init_tool_map:
        template = generate_tool_map_template(input_paths,
                                              Path(args.init_tool_map))
        n_tasks = sum(1 for k in template if not k.startswith("_"))
        print(f"Wrote tool map template ({n_tasks} task(s)) to "
              f"{args.init_tool_map}")
        if not args.out:
            return 0

    if not args.out:
        raise ValueError(
            "Provide --out <dir>, --init-tool-map <path>, or --verify <dir>.")

    summary = convert_bpmn_batch(
        input_paths=input_paths,
        output_dir=Path(args.out),
        project_id=args.project,
        location=args.location,
        lang=args.lang,
        tool_map_path=Path(args.tool_map) if args.tool_map else None,
        inline_subflows=args.inline_subflows,
        max_inline_steps=args.max_inline_steps,
        max_workflow_steps=args.max_workflow_steps,
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        n_conv = summary["converted_count"]
        n_valid = summary["valid_count"]
        n_steps = summary["total_steps"]
        n_orphans = summary["total_orphans_pruned"]
        n_cycles = summary["total_cycles_broken"]
        n_inlined = summary["total_subflows_inlined"]
        n_gaps = summary.get("total_gaps", 0)
        n_blocking = summary.get("blocking_gaps", 0)
        n_err = len(summary["batch_errors"])
        n_warn = len(summary["batch_warnings"])
        print(
            f"Converted {n_conv} BPMN file(s) ({n_valid} valid) -> {args.out}")
        print(f"  steps={n_steps}, orphans_pruned={n_orphans}, "
              f"cycles_broken={n_cycles}, subflows_inlined={n_inlined}, "
              f"gaps={n_gaps} (blocking={n_blocking})")
        if n_err or n_warn:
            print(f"  batch errors={n_err}, warnings={n_warn}")
    return 1 if summary["valid_count"] < summary["converted_count"] else 0


def build_parser() -> argparse.ArgumentParser:
    """Constructs the top-level ``agent-assist-migrator`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="agent-assist-migrator",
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

    def _add_source_filter_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--profile",
            action="append",
            help=("ConversationProfile ID, resource name, or displayName "
                  "(repeatable)"),
        )
        p.add_argument("--workflow",
                       action="append",
                       help="Standalone Workflow ID/name/displayName")
        p.add_argument("--companion-agent",
                       action="append",
                       help="Standalone CompanionAgent ID/name/displayName")
        p.add_argument("--generator",
                       action="append",
                       help="Standalone Generator ID/name/description")
        p.add_argument("--tool",
                       action="append",
                       help="Standalone Tool ID/name/displayName")
        p.add_argument(
            "--all",
            action="store_true",
            help="Export all supported resources in project/location",
        )
        wf_group = p.add_mutually_exclusive_group()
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
        p.add_argument(
            "--workflow-version",
            choices=["DRAFT", "LIVE", "draft", "live"],
            default=None,
            help="Workflow version view to read (DRAFT or LIVE)",
        )
        p.add_argument(
            "--include-ces-apps",
            action="store_true",
            help="Also export referenced CES apps via ces.googleapis.com",
        )

    # export
    p_exp = sub.add_parser(
        "export", help="Export profiles and dependencies to a portable bundle")
    p_exp.add_argument("--project", required=True)
    p_exp.add_argument("--location", default="global")
    _add_source_filter_args(p_exp)
    p_exp.add_argument(
        "--out",
        default="./aa-bundle",
        help="Output bundle directory or .json file (default: ./aa-bundle)",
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
                  "Tools/Workflows/Generators/CompanionAgents"),
        )
        p.add_argument(
            "--strip-unsupported-features",
            action="store_true",
            help=("Omit non-portable SuggestionFeature types (such as "
                  "SPELL_GRAMMAR_CORRECTION) rejected by v2beta1 create/patch"),
        )
        p.add_argument(
            "--strict-refs",
            action="store_true",
            help=("Fail preflight if unmapped external refs, unresolved "
                  "{@TOOL: ...} tags, or source-project refs remain"),
        )
        p.add_argument(
            "--allow-unresolved-refs",
            action="store_true",
            help=("Strip unresolved {@TOOL: ...} tags and unmapped source "
                  "refs instead of failing"),
        )
        p.add_argument(
            "--preserve-target-fields",
            action="append",
            default=[],
            help=("Field dot-path preserved from existing target resources on "
                  "update (repeatable)"),
        )
        p.add_argument(
            "--add-missing-tools",
            action="store_true",
            help=("Add missing CES tools/toolsets into existing target CES "
                  "apps during import"),
        )
        p.add_argument(
            "--decisions-file",
            default=None,
            help=("JSON file mapping source resource names to per-resource "
                  "conflict actions (overwrite/reuse/create-new/bind)"),
        )
        p.add_argument(
            "--ignore-conflicts",
            action="store_true",
            help=("Auto-confirm writes and pick first candidate on ambiguous "
                  "target matches"),
        )
        p.add_argument("--json", action="store_true")
        _add_auth_args(p)

    # plan
    p_plan = sub.add_parser(
        "plan", help="Dry-run migration plan against a target project")
    p_plan.add_argument("--bundle", required=True)
    p_plan.add_argument("--out",
                        default=None,
                        help="Optional path to save plan JSON + fingerprint")
    _add_target_apply_args(p_plan)

    # import
    p_imp = sub.add_parser(
        "import", help="Import an exported bundle into a target project")
    p_imp.add_argument("--bundle", required=True)
    _add_target_apply_args(p_imp)
    p_imp.add_argument("--plan-file",
                       default=None,
                       help="Saved plan JSON whose fingerprint must match")
    p_imp.add_argument(
        "--interactive",
        action="store_true",
        help="Interactively choose per-resource conflict actions")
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
    _add_source_filter_args(p_mig)
    p_mig.add_argument("--save-bundle", default=None)
    _add_target_apply_args(p_mig)
    p_mig.add_argument(
        "--interactive",
        action="store_true",
        help="Interactively choose per-resource conflict actions")
    p_mig.add_argument("--publish-workflows", action="store_true")
    p_mig.add_argument("--dry-run", action="store_true")
    p_mig.add_argument("--yes", "-y", action="store_true")
    p_mig.add_argument("--state-out", default=None)

    # rollback
    p_rb = sub.add_parser(
        "rollback",
        help="Roll back CREATEd (and optionally UPDATEd) target resources",
    )
    p_rb.add_argument("--state", required=True, help="Path to saved state JSON")
    p_rb.add_argument("--target-project", default=None)
    p_rb.add_argument("--location", default=None)
    p_rb.add_argument(
        "--restore-updates",
        action="store_true",
        help="Also restore UPDATEd resources to pre-patch snapshots",
    )
    p_rb.add_argument("--yes", "-y", action="store_true")
    p_rb.add_argument("--json", action="store_true")
    _add_auth_args(p_rb)

    # diff
    p_diff = sub.add_parser(
        "diff",
        help="Compare a bundle or source project against a target project",
    )
    p_diff.add_argument("--bundle", default=None)
    p_diff.add_argument("--source-project", default=None)
    p_diff.add_argument("--source-location", default="global")
    p_diff.add_argument("--profile", action="append")
    p_diff.add_argument("--workflow-version",
                        choices=["DRAFT", "LIVE", "draft", "live"],
                        default=None)
    p_diff.add_argument("--target-project", required=True)
    p_diff.add_argument("--target-location", default=None)
    p_diff.add_argument("--map-file", default=None)
    p_diff.add_argument("--preserve-target-fields", action="append", default=[])
    p_diff.add_argument("--json", action="store_true")
    _add_auth_args(p_diff)

    # workflow (validate / import-batch)
    p_wf = sub.add_parser(
        "workflow",
        help="Validate and batch-import CompanionAgentWorkflow JSON files",
    )
    wf_sub = p_wf.add_subparsers(dest="workflow_command", required=True)

    p_wf_val = wf_sub.add_parser(
        "validate",
        help="Validate workflow JSON file(s) against schema & DAG rules",
    )
    p_wf_val.add_argument("paths", nargs="+", help="JSON files or directories")
    p_wf_val.add_argument("--strict",
                          action="store_true",
                          help="Treat warnings as failures")
    p_wf_val.add_argument("--json", action="store_true")

    p_wf_imp = wf_sub.add_parser(
        "import-batch",
        help="Validate and import workflow JSON file(s) into a project",
    )
    p_wf_imp.add_argument("paths", nargs="+", help="JSON files or directories")
    p_wf_imp.add_argument("--project", required=True, help="Target GCP project")
    p_wf_imp.add_argument("--location", default="global")
    p_wf_imp.add_argument("--source-project", default=None)
    p_wf_imp.add_argument("--map-file", default=None)
    p_wf_imp.add_argument(
        "--on-conflict",
        choices=[c.value for c in ConflictPolicy],
        default=ConflictPolicy.UPDATE.value,
    )
    p_wf_imp.add_argument("--no-preserve-ids", action="store_true")
    p_wf_imp.add_argument("--publish", action="store_true")
    p_wf_imp.add_argument(
        "--companion-agent",
        default=None,
        help="Optional target CompanionAgent ID/name to attach workflows to",
    )
    p_wf_imp.add_argument(
        "--attach-nested-children",
        action="store_true",
        help="Also attach child workflows referenced via NESTED_WORKFLOW",
    )
    p_wf_imp.add_argument("--strict-refs", action="store_true")
    p_wf_imp.add_argument("--allow-unresolved-refs", action="store_true")
    p_wf_imp.add_argument("--dry-run", action="store_true")
    p_wf_imp.add_argument("--yes", "-y", action="store_true")
    p_wf_imp.add_argument("--json", action="store_true")
    _add_auth_args(p_wf_imp)

    # convert-bpmn
    p_bpmn = sub.add_parser(
        "convert-bpmn",
        help="Convert BPMN 2.0 XML workflow(s) to validated CA Workflow JSON",
    )
    p_bpmn.add_argument("inputs", nargs="+", help="XML file(s) or directories")
    p_bpmn.add_argument("--out", default=None, help="Output directory")
    p_bpmn.add_argument("--project", default="PROJECT_ID")
    p_bpmn.add_argument("--location", default="global")
    p_bpmn.add_argument(
        "--lang",
        default="en",
        help="Language code (e.g. en, fr, es, de) or 'both' for EN+FR",
    )
    p_bpmn.add_argument("--tool-map", default=None)
    p_bpmn.add_argument(
        "--init-tool-map",
        default=None,
        help="Scan BPMN inputs and write a frequency-ranked tool_map.json",
    )
    p_bpmn.add_argument(
        "--inline-subflows",
        action="store_true",
        help="Unfurl linked subflows inline into parent workflow steps",
    )
    p_bpmn.add_argument(
        "--max-inline-steps",
        type=int,
        default=20,
        help="Max steps in a single sub-process to inline (0 = unlimited)",
    )
    p_bpmn.add_argument(
        "--max-workflow-steps",
        type=int,
        default=80,
        help="Max total steps per workflow before flagging a blocking gap",
    )
    p_bpmn.add_argument(
        "--verify",
        default=None,
        help="Verify converted workflow JSONs in <dir> against source XMLs",
    )
    p_bpmn.add_argument("--json", action="store_true")

    # migrate-ai-coach
    p_coach = sub.add_parser(
        "migrate-ai-coach",
        help="Convert legacy AI Coach Generator bundle/JSON to CompanionAgent",
    )
    p_coach.add_argument(
        "input",
        help="Exported bundle dir/JSON, git:<ref>[:path], or Generator JSON",
    )
    p_coach.add_argument("--out", required=True, help="Output directory")
    p_coach.add_argument("--project", default="PROJECT_ID")
    p_coach.add_argument("--location", default="global")
    p_coach.add_argument(
        "--ces-app",
        default=None,
        help="Target CES app path (projects/{p}/locations/{us|eu}/apps/{app})",
    )
    p_coach.add_argument("--json", action="store_true")

    # install-skill
    p_skill = sub.add_parser(
        "install-skill",
        help="Install or uninstall the bundled agent-agnostic SKILL.md",
    )
    p_skill.add_argument(
        "--jetski",
        "--gemini",
        dest="jetski",
        action="store_true",
        help="Install to ~/.gemini/config/skills/agent-assist-migrator",
    )
    p_skill.add_argument(
        "--claude",
        action="store_true",
        help="Install to ~/.claude/skills/agent-assist-migrator",
    )
    p_skill.add_argument(
        "--codex",
        action="store_true",
        help="Install to ~/.codex/skills/agent-assist-migrator",
    )
    p_skill.add_argument(
        "--target",
        action="append",
        default=[],
        help="Custom skills root dir (repeatable, e.g. ./.agents/skills)",
    )
    p_skill.add_argument(
        "--all",
        action="store_true",
        help="Install to all detected agent skill directories",
    )
    p_skill.add_argument(
        "--symlink",
        action="store_true",
        help="Symlink from a local source checkout instead of copying",
    )
    p_skill.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove installed skill from selected target(s)",
    )
    p_skill.add_argument("--json", action="store_true")

    return parser


def main(
    argv: Optional[list[str]] = None,
    client_builder: ClientBuilder = _default_client_builder,
) -> int:
    """CLI entry point for ``agent-assist-migrator``."""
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
        if args.command == "rollback":
            return _cmd_rollback(args, client_builder)
        if args.command == "workflow":
            if args.workflow_command == "validate":
                return _cmd_workflow_validate(args)
            if args.workflow_command == "import-batch":
                return _cmd_workflow_import_batch(args, client_builder)
        if args.command == "convert-bpmn":
            return _cmd_convert_bpmn(args)
        if args.command == "migrate-ai-coach":
            return _cmd_migrate_ai_coach(args)
        if args.command == "install-skill":
            return _cmd_install_skill(args)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except (AuthError, ApiError, FileNotFoundError, PermissionError,
            ValueError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
