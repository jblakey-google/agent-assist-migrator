"""Deterministic legacy AI Coach (Generator) to Companion Agent converter."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Optional

from agent_assist_migrator.bundle import load_bundle
from agent_assist_migrator.workflow_validator import validate_companion_agent

_DIRECT_TRIGGER_EVENTS = frozenset({
    "CUSTOMER_MESSAGE",
    "AGENT_MESSAGE",
    "END_OF_UTTERANCE",
})
_TOOL_REF_RE = re.compile(r"\{@TOOL:\s*([^}]+?)\s*\}")


def _sanitize_slug(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", value.strip()).strip("_").lower()
    return cleaned[:63] or fallback


def _convert_legacy_tool_to_ces(
    tool_obj: dict[str, Any],
    *,
    ces_app: str,
) -> tuple[dict[str, Any], str, bool]:
    """Converts a legacy Dialogflow Tool into a CES Tool JSON definition.

    Returns:
        Tuple ``(ces_tool_json, tool_kind, supports_reactive)``.
    """
    display = str(
        tool_obj.get("displayName") or tool_obj.get("toolKey") or
        "legacy_tool").strip()
    tool_key = str(tool_obj.get("toolKey") or _sanitize_slug(display)).strip()
    description = str(tool_obj.get("description") or display).strip()
    slug = _sanitize_slug(tool_key or display, fallback="tool")
    ces_base = ces_app.rstrip("/")
    ces_name = f"{ces_base}/tools/{slug}"

    if isinstance(tool_obj.get("functionSpec"), dict):
        fspec = tool_obj["functionSpec"]
        cf: dict[str, Any] = {
            "name": tool_key or slug,
            "description": description,
        }
        if fspec.get("inputSchema") is not None:
            cf["parameters"] = fspec["inputSchema"]
        if fspec.get("outputSchema") is not None:
            cf["response"] = fspec["outputSchema"]
        # clientFunction tools only support proactive mode in Companion Agent.
        return (
            {
                "name": ces_name,
                "displayName": display,
                "clientFunction": cf,
            },
            "clientFunction",
            False,
        )

    if isinstance(tool_obj.get("openApiSpec"), dict):
        return (
            {
                "name": ces_name,
                "displayName": display,
                "openApiTool": {
                    "name":
                        tool_key or slug,
                    "description":
                        description,
                    "openApiSchema":
                        tool_obj["openApiSpec"].get("textSchema", ""),
                },
            },
            "openApiTool",
            True,
        )

    if isinstance(tool_obj.get("dataStoreSpec"), dict):
        return (
            {
                "name": ces_name,
                "displayName": display,
                "dataStoreTool": {
                    "name": tool_key or slug,
                    "description": description,
                    "dataStoreSpec": tool_obj["dataStoreSpec"],
                },
            },
            "dataStoreTool",
            True,
        )

    return (
        {
            "name": ces_name,
            "displayName": display,
            "clientFunction": {
                "name": tool_key or slug,
                "description": description,
            },
        },
        "clientFunction",
        False,
    )


def convert_ai_coach_generator(
    generator: dict[str, Any],
    *,
    tools: Optional[list[dict[str, Any]]] = None,
    project_id: str = "PROJECT_ID",
    location: str = "global",
    ces_app: Optional[str] = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Converts one AI Coach Generator into a CompanionAgent + CES Tools.

    Args:
        generator: Legacy Dialogflow ``Generator`` dictionary containing
            ``agentCoachingContext``.
        tools: Optional list of legacy Dialogflow ``Tool`` dictionaries.
        project_id: Target GCP project ID for generated CompanionAgent name.
        location: Target GCP location (default ``'global'``).
        ces_app: Optional target CES app resource path
            (``projects/{p}/locations/{us|eu}/apps/{app}``).

    Returns:
        Tuple ``(companion_agent_json, ces_tools_list, report_dict)``.
    """
    ctx = generator.get("agentCoachingContext") or {}
    if not isinstance(ctx, dict):
        raise ValueError(
            "Generator does not contain an 'agentCoachingContext' object.")

    display_name = str(
        generator.get("displayName") or
        generator.get("name", "").split("/")[-1] or
        "Migrated Companion Agent").strip()[:63]
    agent_id = _sanitize_slug(display_name, fallback="migrated_agent")
    target_ces_app = (ces_app or
                      f"projects/{project_id}/locations/us/apps/{agent_id}_app")

    warnings: list[dict[str, str]] = []
    ces_tools: list[dict[str, Any]] = []
    tool_by_key: dict[str, tuple[dict[str, Any], str, bool]] = {}
    for legacy_tool in tools or []:
        if not isinstance(legacy_tool, dict):
            continue
        ces_tool, kind, reactive_ok = _convert_legacy_tool_to_ces(
            legacy_tool, ces_app=target_ces_app)
        ces_tools.append(ces_tool)
        for alias in (
                legacy_tool.get("toolKey"),
                legacy_tool.get("displayName"),
                legacy_tool.get("name"),
        ):
            if isinstance(alias, str) and alias.strip():
                tool_by_key[alias.strip()] = (ces_tool, kind, reactive_ok)

    proactive_refs: set[str] = set()
    reactive_refs: set[str] = set()

    raw_gen_trigger = str(generator.get("triggerEvent") or
                          "CUSTOMER_MESSAGE").strip().upper()
    if raw_gen_trigger in _DIRECT_TRIGGER_EVENTS:
        skill_trigger = raw_gen_trigger
    elif raw_gen_trigger == "MANUAL_CALL":
        skill_trigger = "CUSTOMER_MESSAGE"
        has_any_reactive = any(ok for _, _, ok in tool_by_key.values())
        if not has_any_reactive:
            warnings.append({
                "code":
                    "UNSUPPORTED_TRIGGER_EVENT",
                "message":
                    ("Generator uses MANUAL_CALL triggerEvent but has no "
                     "reactive-capable tools (openApiTool/dataStoreTool); "
                     "defaulted skillTriggeringEvent to CUSTOMER_MESSAGE."),
            })
        else:
            for ces_tool, _, ok in tool_by_key.values():
                if ok:
                    reactive_refs.add(ces_tool["name"])
    else:
        skill_trigger = "CUSTOMER_MESSAGE"
        if raw_gen_trigger and raw_gen_trigger != "TRIGGER_EVENT_UNSPECIFIED":
            warnings.append({
                "code":
                    "UNSUPPORTED_TRIGGER_EVENT",
                "message":
                    (f"Generator triggerEvent {raw_gen_trigger!r} is not "
                     "directly supported; defaulted to CUSTOMER_MESSAGE."),
            })

    guidance_instructions: list[dict[str, Any]] = []
    for idx, instr in enumerate(ctx.get("instructions") or []):
        if not isinstance(instr, dict):
            continue
        title = str(instr.get("displayName") or
                    f"Instruction {idx + 1}").strip()
        cond = str(instr.get("condition") or "").strip()
        agent_action = str(instr.get("agentAction") or "").strip()
        system_action = str(instr.get("systemAction") or "").strip()
        body_parts = [p for p in (agent_action, system_action) if p]
        instruction_text = "\n".join(body_parts)

        referenced_keys = _TOOL_REF_RE.findall(instruction_text)
        raw_trig = str(instr.get("triggeringEvent") or "").strip().upper()

        gi: dict[str, Any] = {
            "displayName": title,
            "instruction": instruction_text,
        }
        if cond:
            gi["condition"] = cond

        if raw_trig in _DIRECT_TRIGGER_EVENTS:
            gi["triggerEvent"] = raw_trig
            for key in referenced_keys:
                if key in tool_by_key:
                    proactive_refs.add(tool_by_key[key][0]["name"])
        elif raw_trig == "MANUAL_CALL":
            matched_reactive = False
            for key in referenced_keys:
                if key in tool_by_key:
                    ces_t, kind, ok = tool_by_key[key]
                    if ok:
                        reactive_refs.add(ces_t["name"])
                        matched_reactive = True
                    else:
                        warnings.append({
                            "code":
                                "PROACTIVE_ONLY_TOOL_IN_MANUAL_CALL",
                            "message":
                                (f"Instruction {title!r} references {kind} "
                                 f"tool {key!r} under MANUAL_CALL; "
                                 "clientFunction does not support "
                                 "reactiveEnabled."),
                        })
            if not matched_reactive:
                warnings.append({
                    "code":
                        "UNSUPPORTED_TRIGGER_EVENT",
                    "message":
                        (f"Instruction {title!r} uses MANUAL_CALL without a "
                         "reactive-capable tool."),
                })
        elif raw_trig == "TOOL_CALL_COMPLETION":
            warnings.append({
                "code":
                    "UNSUPPORTED_TRIGGER_EVENT",
                "message":
                    (f"Instruction {title!r} uses TOOL_CALL_COMPLETION which "
                     "is not supported on guidanceInstructions."),
            })
            warnings.append({
                "code":
                    "WORKFLOW_CANDIDATE",
                "message":
                    (f"Instruction {title!r} chains off TOOL_CALL_COMPLETION; "
                     "consider converting this sequence into a "
                     "CompanionAgentWorkflow."),
            })
        else:
            for key in referenced_keys:
                if key in tool_by_key:
                    proactive_refs.add(tool_by_key[key][0]["name"])

        guidance_instructions.append(gi)

    ces_tool_specs: list[dict[str, Any]] = []
    seen_ces_names: set[str] = set()
    for ces_tool, _, reactive_ok in tool_by_key.values():
        tname = ces_tool["name"]
        if tname in seen_ces_names:
            continue
        seen_ces_names.add(tname)
        is_reactive = reactive_ok and (tname in reactive_refs)
        is_proactive = (tname in proactive_refs) or not is_reactive
        spec: dict[str, Any] = {
            "cesTool": tname,
            "confirmationRequirement": "NOT_REQUIRED",
            "proactiveEnabled": is_proactive,
        }
        if is_reactive:
            spec["reactiveEnabled"] = True
        ces_tool_specs.append(spec)

    overarching = str(ctx.get("overarchingGuidance") or "").strip()
    companion_agent: dict[str, Any] = {
        "name": (f"projects/{project_id}/locations/{location}/"
                 f"companionAgents/{agent_id}"),
        "displayName":
            display_name,
        "description":
            str(generator.get("description") or display_name),
        "skillConfigs": [{
            "skillTriggeringEvent": skill_trigger,
            "guidanceSkillConfig": {
                "overarchingGuidance": overarching,
                "guidanceInstructions": guidance_instructions,
            },
        }],
    }
    if ces_tool_specs:
        companion_agent["cesToolSpecs"] = ces_tool_specs

    hygiene = validate_companion_agent({
        "displayName": display_name,
        "overarchingGuidance": overarching,
        "guidanceInstructions": guidance_instructions,
        "cesToolSpecs": ces_tool_specs,
    })
    for issue in hygiene.issues:
        warnings.append({
            "code": issue.code,
            "message": issue.message,
        })

    report = {
        "source_generator": generator.get("name", display_name),
        "companion_agent": companion_agent["name"],
        "instruction_count": len(guidance_instructions),
        "ces_tool_count": len(ces_tools),
        "warnings": warnings,
    }
    return companion_agent, ces_tools, report


def migrate_ai_coach_bundle(
    input_path: Path | str,
    output_dir: Path,
    *,
    project_id: str = "PROJECT_ID",
    location: str = "global",
    ces_app: Optional[str] = None,
) -> dict[str, Any]:
    """Converts AI Coach generator(s) from a bundle or JSON file to disk."""
    raw = str(input_path)
    generators: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []

    if raw.startswith("git:") or Path(raw).is_dir():
        bundle = load_bundle(raw)
        generators = [
            g for g in bundle.generators
            if isinstance(g.get("agentCoachingContext"), dict)
        ]
        tools = list(bundle.tools)
    else:
        data = json.loads(Path(raw).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "agentCoachingContext" in data:
            generators = [data]
        elif isinstance(data, dict) and "generators" in data:
            bundle = load_bundle(raw)
            generators = [
                g for g in bundle.generators
                if isinstance(g.get("agentCoachingContext"), dict)
            ]
            tools = list(bundle.tools)
        else:
            raise ValueError(
                f"No AI Coach generators with agentCoachingContext in {raw!r}.")

    if not generators:
        raise ValueError(
            f"No AI Coach generators with agentCoachingContext in {raw!r}.")

    output_dir.mkdir(parents=True, exist_ok=True)
    agents_dir = output_dir / "companion_agents"
    tools_dir = output_dir / "ces_tools"
    agents_dir.mkdir(parents=True, exist_ok=True)
    tools_dir.mkdir(parents=True, exist_ok=True)

    reports: list[dict[str, Any]] = []
    for gen in generators:
        ca, ces_tools, rep = convert_ai_coach_generator(
            gen,
            tools=tools,
            project_id=project_id,
            location=location,
            ces_app=ces_app,
        )
        ca_slug = ca["name"].split("/")[-1]
        (agents_dir / f"{ca_slug}.json").write_text(json.dumps(ca, indent=2) +
                                                    "\n",
                                                    encoding="utf-8")
        for ct in ces_tools:
            t_slug = ct["name"].split("/")[-1]
            (tools_dir / f"{t_slug}.json").write_text(json.dumps(ct, indent=2) +
                                                      "\n",
                                                      encoding="utf-8")
        reports.append(rep)

    summary = {
        "converted_agents": len(reports),
        "total_warnings": sum(len(r["warnings"]) for r in reports),
        "reports": reports,
    }
    (output_dir / "ai_coach_migration_report.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
